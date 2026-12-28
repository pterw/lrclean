"""Check CLI configuration, refusal order, and command routing on synthetic trees."""

import contextlib
import csv
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import types
import unittest
from contextlib import contextmanager
from unittest import mock

import lrclean
import synth
from lrclean import catalogs, cli, cli_common, classify, config, mover_files, mover_gate, mover_list, paths, store
from mover_world import BATCH

NOW = "2026-01-01T00:00:00Z"
KEYS = ("library_roots", "backup_roots", "catalog_roots", "photo_root", "group_depth",
        "exclude", "live_catalog", "old_states", "excluded_catalogs")

class CliFixture:
    """A synthetic library, backup and catalog tree with a tool folder inside the library (rule 14).

    Not a TestCase: `fresh_cli()` builds one per scenario, `CliCase` builds one per test. `build` writes
    only under `top`; whoever owns `top` removes it."""

    def build(self, top):
        self.top = top
        self.lib = os.path.join(self.top, "lib")
        self.backup = os.path.join(self.top, "backup")
        self.cats = os.path.join(self.top, "cats")
        self.base = os.path.join(self.lib, "tool")  # inside a scanned root (rule 14)
        self.catalog = os.path.join(self.cats, "shoot-a.lrcat")
        synth.make_tree(self.lib, {"shoot-a/IMG_0001.ARW": b"a" * 100,
                                   "shoot-a/IMG_0002.ARW": b"b" * 100,
                                   "tool/stray/IMG_9999.ARW": b"z"})
        synth.make_tree(self.backup, {"x/IMG_0001.ARW": b"a" * 100})
        os.makedirs(self.cats)
        synth.make_catalog(self.catalog, [{"root": self.lib.replace("\\", "/") + "/",
                                           "folder": "shoot-a/", "base": "IMG_0001"}])
        self.config = {
            "library_roots": [self.lib], "backup_roots": [self.backup],
            "catalog_roots": [self.cats], "photo_root": self.lib, "group_depth": 1,
            "exclude": [], "live_catalog": None, "old_states": [], "excluded_catalogs": [],
        }
        self.write_config(self.config)

    def write_config(self, config):
        work = os.path.join(self.base, "work")
        os.makedirs(paths.fs_path(work), exist_ok=True)
        with open(paths.fs_path(os.path.join(work, "config.json")), "w", encoding="utf-8", newline="\n") as handle:
            json.dump(config, handle)

    def run_cli(self, *argv, **injected):
        injected = {"processes": lambda: ["explorer.exe"], "now": lambda: NOW,
                    "attrs_of": lambda path, st: 0, **injected}
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--base", self.base, *argv], **injected)
        self.stdout = out.getvalue()
        return code, err.getvalue()

    def rows(self, sql):
        con = sqlite3.connect(os.path.join(self.base, "work", "lrclean.sqlite"))
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()

    def out_dir(self):
        return os.path.join(self.base, "out")

@contextmanager
def fresh_cli(kind=CliFixture):
    """Yield a built `kind` in a new temporary folder and remove the folder when the block ends."""
    with tempfile.TemporaryDirectory() as top:
        fx = kind()
        fx.build(top)
        yield fx

class CliCase(CliFixture, unittest.TestCase):
    def setUp(self):
        self.build(self.enterContext(tempfile.TemporaryDirectory()))

class ConfigTests(CliCase):
    def files_under_top(self):
        return sorted(os.path.join(d, name) for d, dirs, files in os.walk(self.top) for name in dirs + files)

    def refused(self, name, key, change, named):
        """`catalogs` exits 2 on this configuration, names `key` and each of `named`, and writes nothing."""
        with self.subTest(name):
            self.write_config({**self.config, **change})
            before = self.files_under_top()
            code, err = self.run_cli("catalogs")
            self.assertEqual(code, 2)
            for text in (key, *named):
                self.assertIn(text, err)
            self.assertEqual(self.files_under_top(), before)
            self.assertFalse(os.path.exists(self.out_dir()))

    def test_a_path_spelled_wrongly_is_refused_for_every_key_before_anything_is_written(self):
        """GIVEN a malformed or relative path spelling in any config path key,
        WHEN catalogs runs,
        THEN it exits 2 naming the key and path before writing anything."""
        os.makedirs(os.path.join(self.cats, "a"))
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.top)
        self.assertTrue(os.path.isdir("cats"))  # the relative path exists, so only the check refuses it
        spellings = {
            "relative path": "cats",
            "drive-relative path": os.path.splitdrive(self.lib)[0] + "shoot-a",
            "doubled trailing separator": self.lib + "\\\\",
            "doubled interior separator": self.lib + "/shoot-a//other",
            "extended path with forward slashes": "\\\\?\\" + self.lib.replace("\\", "/"),
            "doubled separator inside a UNC path": "\\\\server\\share\\\\x",
            "dot segment": self.lib + "/shoot-a/..",
            "lone dot segment": self.lib + "/.",
            "dot segment between backslashes": self.lib + "\\shoot-a\\..\\x",
            "lone dot between backslashes": self.lib + "\\.\\x",
            "tab inside an absolute path": os.path.join(self.lib, "x\ty"),
            "newline inside an absolute path": os.path.join(self.lib, "x\ny"),
            "unit separator inside an absolute path": os.path.join(self.lib, "x\x1fy"),
        }
        controls = ("tab", "newline", "unit separator")
        for name in controls:
            self.assertTrue(os.path.isabs(spellings[f"{name} inside an absolute path"]))
        for key in (*config.LIST_KEYS, "photo_root", "live_catalog"):
            for name, item in spellings.items():
                change = {key: [item] if key in config.LIST_KEYS else item}
                fix = ["forward slashes"] if name.startswith(controls) else []
                self.refused(f"{key}: {name}", key, change, [repr(item), *fix])

    def test_a_root_ending_in_a_dot_or_a_space_is_refused_and_names_the_key(self):
        """GIVEN a root of any root key with a folder name that ends in a dot or a space,
        WHEN catalogs runs,
        THEN it exits 2 naming the key and the root before writing anything, because Windows would open another
        folder (Rule 38)."""
        spellings = {
            "trailing dot": self.lib + ".",
            "trailing space": self.lib + " ",
            "dot inside": os.path.join(self.lib + ".", "x"),
            "space inside": os.path.join(self.lib + " ", "x"),
        }
        for name, item in spellings.items():
            if name != "space inside":  # Windows keeps a space at the end of a folder name when a name follows
                self.assertNotEqual(os.path.abspath(item), item)
        for key in ("library_roots", "backup_roots", "catalog_roots", "archive_roots", "photo_root"):
            for name, item in spellings.items():
                change = {key: [item] if key in config.LIST_KEYS else item}
                self.refused(f"{key}: {name}", key, change, [repr(item), "dot or a space"])

    def test_a_base_ending_in_a_dot_or_a_space_is_refused_before_anything_is_created(self):
        """GIVEN a --base that ends in a dot or a space beside a tool folder of the plain name,
        WHEN catalogs runs,
        THEN it exits 2 naming --base and its spelling, and creates nothing in the plain folder (Rule 38)."""
        for spelled in (self.base + ".", self.base + " "):
            with self.subTest(base=spelled):
                self.assertEqual(os.path.abspath(spelled), self.base)
                before = self.files_under_top()
                code, err = self.run_cli("--base", spelled, "catalogs")
                self.assertEqual(code, 2)
                self.assertIn("--base", err)
                self.assertIn(repr(spelled), err)
                self.assertEqual(self.files_under_top(), before)

    def test_a_relative_base_that_leads_to_an_odd_folder_name_is_refused_before_anything_is_created(self):
        """GIVEN a tool folder in, and one below, a folder whose name ends in a space, and a tool folder in its
        neighbour without the space,
        WHEN catalogs runs with a relative --base from inside them,
        THEN it exits 2 naming --base and the whole path, and creates no database in any of them: Windows drops the
        space at the end of a whole path, so the tool would work in the neighbour (Rule 38)."""
        top = synth.long_tree(self)
        odd, sub, plain = os.path.join(top, "tool "), os.path.join(top, "tool ", "sub"), os.path.join(top, "tool")
        self.assertEqual(os.path.abspath(odd), plain)
        for folder in (odd, sub, plain):
            self.base = folder
            self.write_config(self.config)
        cases = ((odd + os.sep, ".", odd), (sub, "..", odd), (sub, ".", sub), (paths.fs_path(sub), ".", sub))
        for here, spelled, whole in cases:
            with self.subTest(here=here, base=spelled), contextlib.chdir(here):
                code, err = self.run_cli("--base", spelled, "catalogs")
                self.assertEqual(code, 2)
                self.assertIn("--base", err)
                self.assertIn(repr(whole), err)
                for folder in (odd, sub, plain):
                    self.assertEqual(os.listdir(paths.fs_path(os.path.join(folder, "work"))), ["config.json"])

    def test_a_nested_pair_or_a_shared_folder_is_refused_in_any_spelling_and_names_both_entries(self):
        """GIVEN nested, duplicate, or overlapping root paths in any spelling,
        WHEN catalogs runs,
        THEN it exits 2 naming both entries and writes nothing."""
        nested = os.path.join(self.lib, "shoot-a")
        in_backup = os.path.join(self.backup, "x")
        in_cats = os.path.join(self.cats, "a")
        slashed = nested.replace("\\", "/")
        upper = nested.upper()  # the whole child in capitals, so its start differs in case from the parent's
        photo_root = self.base.replace("\\", "/").upper() + "/stray"
        self.assertNotEqual(nested, upper)
        self.assertNotEqual(nested, slashed)
        cases = {
            "library child before parent": ("library_roots", {"library_roots": [nested, self.lib]},
                                            [nested, self.lib]),
            "library parent before child": ("library_roots", {"library_roots": [self.lib, nested]},
                                            [nested, self.lib]),
            "library duplicate": ("library_roots", {"library_roots": [self.lib, self.lib]}, [self.lib]),
            "backup nested": ("backup_roots", {"backup_roots": [self.backup, in_backup]},
                              [self.backup, in_backup]),
            "catalog nested": ("catalog_roots", {"catalog_roots": [self.cats, in_cats]}, [self.cats, in_cats]),
            "backup inside library": ("backup_roots", {"backup_roots": [nested]},
                                      ["library_roots", self.lib, nested]),
            "library inside backup": ("backup_roots", {"library_roots": [in_backup]},
                                      ["library_roots", self.backup, in_backup]),
            "child in another letter case": ("library_roots", {"library_roots": [self.lib, upper]},
                                             [self.lib, upper]),
            "child with forward slashes": ("library_roots", {"library_roots": [self.lib, slashed]},
                                           [self.lib, slashed]),
            "parent with a trailing separator": ("library_roots",
                                                 {"library_roots": [self.lib + os.sep, nested]},
                                                 [self.lib + os.sep, nested]),
            "photo root is the base": ("photo_root", {"photo_root": self.base}, [self.base, "outside"]),
            "photo root inside the base": ("photo_root", {"photo_root": os.path.join(self.base, "stray")},
                                           [os.path.join(self.base, "stray"), self.base, "outside"]),
            "photo root inside the base in another case and slash": (
                "photo_root", {"photo_root": photo_root}, [photo_root, self.base, "outside"]),
        }
        os.makedirs(in_cats)
        for name, (key, change, named) in cases.items():
            self.refused(name, key, change, [repr(text) if os.path.isabs(text) else text for text in named])  # paths as the message spells them

    def test_spellings_and_layouts_that_are_read_rightly_still_load(self):
        """GIVEN valid configs with forward slashes, UNC/extended prefixes, casing, sibling roots, an unknown key, or
        a catalog or an excluded folder whose path holds a name that ends in a dot or a space,
        WHEN load_config parses them,
        THEN all load without ConfigError, so a newer config key still loads."""
        path = os.path.join(self.base, "work", "config.json")
        drive = os.path.splitdrive(self.lib)[0] + "\\"
        cases = {
            "forward slashes": {"library_roots": [self.lib.replace("\\", "/")]},
            "UNC prefix": {"catalog_roots": [r"\\server\share\cats"]},
            "extended prefix": {"library_roots": ["\\\\?\\" + self.lib]},
            "trailing separator": {"library_roots": [self.lib + os.sep]},
            "other letter case": {"library_roots": [self.lib.upper()]},
            "catalog root inside a library root": {"catalog_roots": [os.path.join(self.lib, "cats")]},
            "a drive root beside a catalog root inside it": {"library_roots": [drive], "backup_roots": []},
            "sibling roots that share a prefix": {"library_roots": [os.path.join(self.top, "photos"),
                                                                    os.path.join(self.top, "photos2")]},
            "a pair in another case and with forward slashes": {
                "library_roots": [self.lib.upper()], "backup_roots": [self.backup.replace("\\", "/")]},
            "an unknown key": {"unknown_key": "ignored"},
            "exclude ending in a dot": {"exclude": [self.lib + "\\old."]},
            "old state in a folder ending in a space": {"old_states": [os.path.join(self.cats + " ", "a.lrcat")]},
            "live catalog in a folder ending in a dot": {
                "live_catalog": os.path.join(self.cats + ".", "live.lrcat")},
            "excluded catalog in a folder ending in a dot": {
                "excluded_catalogs": [os.path.join(self.cats + ".", "b.lrcat")]},
        }
        self.assertNotEqual(self.lib.upper(), self.lib)
        for name, change in cases.items():
            with self.subTest(name):
                self.write_config({**self.config, **change})
                try:
                    config.load_config(path)
                except config.ConfigError as exc:
                    self.fail(f"refused: {exc}")

    def test_load_config_reads_a_config_in_a_folder_whose_name_ends_in_a_dot(self):
        """GIVEN a valid config.json and a missing config.json in folders whose names end in a dot,
        WHEN config.load_config reads each,
        THEN the first loads the configuration through the path rule and the second raises ConfigError naming the
        plain path without the extended prefix (#21)."""
        root = synth.long_tree(self)
        folder = os.path.join(root, "w.")
        path = os.path.join(folder, "config.json")
        os.makedirs(paths.fs_path(folder))
        with open(paths.fs_path(path), "w", encoding="utf-8", newline="\n") as handle:
            json.dump(self.config, handle)
        self.assertNotEqual(os.path.abspath(path), path)
        cfg = config.load_config(path)
        self.assertEqual(cfg.photo_root, self.config["photo_root"])
        empty = os.path.join(root, "empty.")
        os.makedirs(paths.fs_path(empty))
        missing = os.path.join(empty, "config.json")
        with self.assertRaises(config.ConfigError) as caught:
            config.load_config(missing)
        message = str(caught.exception)
        self.assertTrue(message.startswith(missing), message)
        self.assertNotIn("?\\", message)

    def test_every_key_is_required_and_named(self):
        """GIVEN a config missing any required key,
        WHEN catalogs runs,
        THEN it exits 2 and names the missing key."""
        for key in KEYS:
            with self.subTest(key=key):
                self.write_config({k: v for k, v in self.config.items() if k != key})
                code, err = self.run_cli("catalogs")
                self.assertEqual(code, 2)
                self.assertIn(key, err)

    def test_wrong_types_and_bad_files_are_refused(self):
        """GIVEN wrong field types, invalid JSON, or a missing config file,
        WHEN catalogs runs,
        THEN it exits 2 and names the offending key or file."""
        cases = {
            "string root": ("library_roots", {"library_roots": self.lib}),
            "non-string in a list": ("catalog_roots", {"catalog_roots": [5]}),
            "bool depth": ("group_depth", {"group_depth": True}),
            "zero depth": ("group_depth", {"group_depth": 0}),
            "float depth": ("group_depth", {"group_depth": 1.5}),
            "number catalog": ("live_catalog", {"live_catalog": 5}),
        }
        for name, (key, change) in cases.items():
            with self.subTest(name=name):
                self.write_config({**self.config, **change})
                code, err = self.run_cli("catalogs")
                self.assertEqual(code, 2)
                self.assertIn(key, err)
        path = os.path.join(self.base, "work", "config.json")
        for name, text in (("not json", "not json"), ("not an object", "[]")):
            with self.subTest(name=name):
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(text)
                self.assertEqual(self.run_cli("catalogs")[0], 2)
        os.remove(path)
        code, err = self.run_cli("catalogs")
        self.assertEqual((code, "config.json" in err), (2, True))

class OrderTests(CliCase):
    def test_issue25_a_linked_work_stops_stage_undo_and_purge_before_the_database_opens_rule_38(self):
        """GIVEN a work folder that is a directory junction,
        WHEN stage, undo, purge, or catalogs runs,
        THEN all exit 2 before opening or creating the database, and catalogs succeeds once unlinked (Rules 6, 38)."""
        for argv in (("stage", "absent.csv", "--approved-sha256", "0" * 64),
                     ("purge", BATCH), ("undo", BATCH), ("catalogs",)):
            with self.subTest(argv[0]), fresh_cli() as fx:
                if argv[0] == "stage":
                    argv = (argv[0], os.path.join(fx.top, argv[1]), *argv[2:])
                work = os.path.join(fx.base, "work")
                shutil.move(os.path.join(work, "config.json"), os.path.join(fx.cats, "config.json"))
                shutil.rmtree(work)
                made = subprocess.run(["cmd", "/c", "mklink", "/J", work, fx.cats], capture_output=True, text=True)
                self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
                try:
                    names = sorted(os.listdir(fx.cats))
                    self.assertNotIn("lrclean.sqlite", names)
                    code, err = fx.run_cli(*argv)
                    self.assertEqual(code, 2)
                    self.assertIn(work, err)
                    self.assertIn("is a link", err)
                    self.assertEqual(sorted(os.listdir(fx.cats)), names)
                finally:
                    if os.path.exists(work):
                        os.rmdir(work)
                if argv[0] == "catalogs":
                    os.makedirs(work)
                    shutil.move(os.path.join(fx.cats, "config.json"), os.path.join(work, "config.json"))
                    self.assertEqual(fx.run_cli("catalogs"), (0, ""))
                    self.assertTrue(os.path.exists(os.path.join(work, "lrclean.sqlite")))

    def test_a_link_at_work_or_its_snapshot_folders_stops_catalogs_and_the_original_is_untouched_rule_6(self):
        """GIVEN a junction at work, work/catalogs, or a snapshot folder,
        WHEN catalogs runs,
        THEN it exits 2 and leaves original catalogs and sidecar files untouched (Rule 6)."""
        def original_files(fx):
            out = {}
            for suffix in ("", "-wal", "-shm"):
                path = fx.catalog + suffix
                with open(path, "rb") as handle:
                    out[suffix] = (os.stat(path).st_size, os.stat(path).st_mtime_ns,
                                   hashlib.sha256(handle.read()).hexdigest())
            return out

        wal, shm = b"W" * 4096, b"M" * 1024
        self.assertNotEqual((len(wal), wal[:1]), (len(shm), shm[:1]))
        # (name, the linked folder under work, whether the catalog folder's own listing is checked)
        for name, linked, listing_checked in (("snapshot folder", ("catalogs", "shoot-a-x"), True),
                                              ("work/catalogs", ("catalogs",), True), ("work", (), False)):
            with self.subTest(name), fresh_cli() as fx:
                for suffix, data in (("-wal", wal), ("-shm", shm)):
                    with open(fx.catalog + suffix, "wb") as handle:
                        handle.write(data)
                work = os.path.join(fx.base, "work")
                if not linked:  # the command reads config.json in the catalog's folder
                    shutil.move(os.path.join(work, "config.json"), os.path.join(fx.cats, "config.json"))
                    shutil.rmtree(work)
                else:
                    os.makedirs(os.path.join(work, *linked[:-1]), exist_ok=True)
                link = os.path.join(work, *linked)
                synth.make_junction(self, link, fx.cats)
                before, names = original_files(fx), sorted(os.listdir(fx.cats))
                held = sorted(os.listdir(os.path.join(work, "catalogs"))) if listing_checked else None
                code, err = fx.run_cli("catalogs")
                self.assertEqual(code, 2)
                self.assertIn(link, err)
                self.assertEqual(original_files(fx), before)
                if listing_checked:
                    self.assertEqual(sorted(os.listdir(fx.cats)), names)
                    self.assertEqual(sorted(os.listdir(os.path.join(work, "catalogs"))), held)

    def test_lightroom_running_refuses_catalogs_and_copies_nothing(self):
        """GIVEN a running Lightroom process,
        WHEN catalogs runs,
        THEN it exits 3, copies no catalogs, and creates no work database (Rule 6)."""
        code, err = self.run_cli("catalogs", processes=lambda: ["lightroom.exe"])
        self.assertEqual(code, 3)
        self.assertFalse(os.path.exists(os.path.join(self.base, "work", "catalogs")))
        self.assertFalse(os.path.exists(os.path.join(self.base, "work", "lrclean.sqlite")))

    def test_catalog_scan_reraises_an_unrelated_runtime_error(self):
        """GIVEN a process-enumeration RuntimeError unrelated to Lightroom detection,
        WHEN catalogs runs,
        THEN the unexpected RuntimeError is reraised."""
        failure = RuntimeError("boom")
        for call, side_effect in (("first", [failure]), ("second", [["explorer.exe"], failure])):
            with self.subTest(call=call):
                processes = mock.Mock(side_effect=side_effect)
                with self.assertRaises(RuntimeError) as caught:
                    self.run_cli("catalogs", processes=processes)
                self.assertIs(caught.exception, failure)

    def test_steps_out_of_order_exit_with_a_message(self):
        """GIVEN commands invoked before catalogs or inventory has run,
        WHEN inventory, hash, verify, or report runs,
        THEN each exits 4 naming the required prior step and fresh folders create no database (Rule 1)."""
        for argv in (("inventory",), ("hash",), ("verify",), ("report",)):
            with self.subTest(fresh=argv[0]), fresh_cli() as fx:
                if argv[0] == "verify":
                    argv = ("verify", fx.lib)
                code, err = fx.run_cli(*argv)
                self.assertEqual(code, 4)
                self.assertIn("run catalogs first", err)
                self.assertFalse(os.path.exists(os.path.join(fx.base, "work", "lrclean.sqlite")))
        for argv in (("hash",), ("report",)):
            with self.subTest(after_catalogs=argv[0]), fresh_cli() as fx:
                self.assertEqual(fx.run_cli("catalogs")[0], 0)
                code, err = fx.run_cli(*argv)
                self.assertEqual(code, 4)
                self.assertIn("run inventory first", err)

    def test_report_after_a_newer_catalogs_scan_writes_nothing(self):
        """GIVEN a catalogs scan newer than the latest files scan,
        WHEN report runs,
        THEN it exits 4 prompting to rerun inventory and writes no output (Rule 1)."""
        for step in ("catalogs", "inventory", "catalogs"):
            self.assertEqual(self.run_cli(step)[0], 0)
        code, err = self.run_cli("report")
        self.assertEqual(code, 4)
        self.assertIn("run inventory again", err)
        self.assertFalse(os.path.exists(self.out_dir()))

    def test_report_with_a_library_root_never_scanned_writes_nothing(self):
        """GIVEN a catalogs scan with no files scan for the library root,
        WHEN report runs,
        THEN it exits 4 and writes no output directory (Rule 1)."""
        self.assertEqual(self.run_cli("catalogs")[0], 0)
        code, _ = self.run_cli("report")
        self.assertEqual(code, 4)
        self.assertFalse(os.path.exists(self.out_dir()))

class ExitCodeTests(CliCase):
    def test_each_handled_error_ends_the_command_with_its_own_exit_code_and_cause(self):
        """GIVEN a command that raises one of the errors main handles, including an OSError with a prefixed name,
        WHEN main runs it,
        THEN the exit code is the one the guide gives that error and stderr holds its cause without the prefix."""
        plain = "C:\\shoot-a\\IMG_0001.ARW"
        prefixed = "\\\\?\\" + plain
        cases = (
            (sqlite3.DatabaseError("cause-a"), 6, "database error", "cause-a"),
            (PermissionError("cause-b"), 6, "stopped on an error", "cause-b"),
            (OSError(13, "denied", prefixed), 6, "stopped on an error", str(OSError(13, "denied", plain))),
            (config.ConfigError("key-c", "cause-c"), 2, "configuration error: key-c: cause-c",
             "key-c: cause-c"),
            (mover_gate.Refusal(3, "cause-d"), 3, "cause-d", "cause-d"),
            (mover_gate.Refusal(4, "cause-e"), 4, "cause-e", "cause-e"),
            (catalogs.LightroomRunning("cause-f"), 3, "cause-f", "cause-f"),
            (cli_common.StepMissing("cause-g"), 4, "cause-g", "cause-g"),
        )
        for error, expected, text, cause in cases:
            with self.subTest(error=repr(error)), \
                    mock.patch.dict(cli._COMMANDS, {"backup-run": mock.Mock(side_effect=error)}):
                code, err = self.run_cli("backup-run", "unread.csv")
                self.assertEqual(code, expected)
                self.assertIn(text, err)
                self.assertIn(cause, err)
                self.assertNotIn("?\\", err)

    def test_version_is_printed_without_a_command_a_tool_folder_or_a_configuration(self):
        """GIVEN an empty folder without work/config.json,
        WHEN --version is given with --base naming that folder and no command,
        THEN it ends with exit 0, prints only the version of the running package and writes nothing, so that a user
        can ask any copy which version it is (guide, "Running")."""
        self.assertRegex(lrclean.__version__, r"\A[0-9]+\.[0-9]+\.[0-9]+\Z")
        empty = self.enterContext(tempfile.TemporaryDirectory())
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as stopped:
            cli.main(["--base", empty, "--version"])
        self.assertEqual(stopped.exception.code, 0)
        self.assertEqual(out.getvalue(), f"lrclean {lrclean.__version__}\n")
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(os.listdir(empty), [])


class WiringTests(CliCase):
    def run_all(self, **injected):
        for step in ("catalogs", "inventory", "hash", "report"):
            code, err = self.run_cli(step, **injected)
            self.assertEqual((step, code, err), (step, 0, ""))

    def test_full_run_writes_eleven_files_and_summary(self):
        """GIVEN a complete library and backup tree,
        WHEN catalogs, inventory, hash, report, and verify run,
        THEN all 11 CSV reports and summary.md are written and verify exits 0."""
        self.run_all()
        names = sorted(os.listdir(self.out_dir()))
        self.assertEqual(len(names), 12)
        self.assertIn("summary.md", names)
        self.assertEqual(self.run_cli("verify", self.lib)[0], 0)

    def test_base_inside_a_scanned_root_is_not_walked(self):
        """GIVEN the tool base folder located inside a scanned library root,
        WHEN a full Phase A run executes,
        THEN files under the tool folder are pruned from the inventory (Rule 14)."""
        self.run_all()
        under = self.rows("SELECT path_orig FROM file WHERE path_norm LIKE '%/tool/%'")
        self.assertEqual(under, [])
        self.assertTrue(self.rows("SELECT 1 FROM file WHERE path_norm LIKE '%/shoot-a/%'"))

    def test_owner_excluded_stale_catalog_does_not_limit_coverage(self):
        """GIVEN a stale or unreadable catalog toggled in excluded_catalogs,
        WHEN the full pipeline runs,
        THEN coverage is limited only when the bad catalog is not excluded (Rule 5)."""
        gone = types.SimpleNamespace(st_size=-1, st_mtime_ns=-1)

        def stat(path, **kwargs):
            return gone if str(path).endswith(".lrcat") else os.stat(path, **kwargs)

        for excluded, expected in (([], True), ([self.catalog], False)):
            with self.subTest(excluded=excluded):
                self.write_config({**self.config, "excluded_catalogs": excluded})
                self.run_all(stat=stat)
                with open(os.path.join(self.out_dir(), "summary.md"), encoding="utf-8") as handle:
                    self.assertEqual("(limits coverage)" in handle.read(), expected)
        bad = os.path.join(self.cats, "bad.lrcat")
        synth.make_unreadable(bad)
        for excluded, expected in (([self.catalog], True), ([self.catalog, bad], False)):
            with self.subTest(unreadable_excluded=bad in excluded):
                self.write_config({**self.config, "excluded_catalogs": excluded})
                self.run_all()
                with open(os.path.join(self.out_dir(), "summary.md"), encoding="utf-8") as handle:
                    self.assertEqual("(limits coverage)" in handle.read(), expected)

    def test_catalog_whose_wal_file_or_lock_changed_since_its_snapshot_limits_coverage(self):
        """GIVEN a catalog snapshot whose -wal size grows or .lock file appears after snapshotting,
        WHEN report runs,
        THEN summary.md reports limited coverage (Rules 5, 6)."""
        wal, lock = self.catalog + "-wal", self.catalog + ".lock"

        def write(path, size):
            with open(path, "wb") as handle:
                handle.write(b"x" * size)

        write(wal, 10)  # present at the snapshot, so the stored wal_bytes is 10
        for step in ("catalogs", "inventory", "hash"):
            self.assertEqual(self.run_cli(step)[0], 0)

        def limited():
            self.assertEqual(self.run_cli("report"), (0, ""))
            with open(os.path.join(self.out_dir(), "summary.md"), encoding="utf-8") as handle:
                return "(limits coverage)" in handle.read()

        with self.subTest("unchanged"):
            self.assertFalse(limited())
        with self.subTest("a .lock file appeared"):
            write(lock, 0)
            self.assertTrue(limited())
            os.remove(lock)
        with self.subTest("the -wal file grew"):
            write(wal, 20)
            self.assertTrue(limited())
        with self.subTest("a .lock file already there at the snapshot"):
            write(lock, 0)
            for step in ("catalogs", "inventory", "hash"):
                self.assertEqual(self.run_cli(step)[0], 0)
            self.assertFalse(limited())

    def test_catalog_that_appeared_after_the_catalogs_scan_limits_coverage(self):
        """GIVEN a new catalog, unlistable folder, or disconnected catalog root appearing after catalogs scan,
        WHEN report runs,
        THEN coverage is limited unless excluded and safe candidates drop to zero (Rule 5)."""
        # IMG_0002 is a byte-identical unrecorded twin of the recorded IMG_0001: a safe candidate
        # until a catalog saved after the catalogs step records it
        with open(os.path.join(self.lib, "shoot-a", "IMG_0002.ARW"), "wb") as handle:
            handle.write(b"a" * 100)
        os.makedirs(os.path.join(self.cats, "sub"))
        for step in ("catalogs", "inventory", "hash"):
            self.assertEqual(self.run_cli(step)[0], 0)
        late = os.path.join(self.cats, "late.lrcat")
        root = self.lib.replace("\\", "/") + "/"

        def unlistable(path):
            if str(path).rstrip("/\\").endswith("sub"):
                raise PermissionError(path)
            return os.scandir(path)

        def reported(**injected):
            self.assertEqual(self.run_cli("report", **injected), (0, ""))
            with open(os.path.join(self.out_dir(), "summary.md"), encoding="utf-8") as handle:
                summary = handle.read()
            with open(os.path.join(self.out_dir(), "03_safe_candidates.csv"),
                      encoding="utf-8-sig", newline="") as handle:
                safe = len(list(csv.reader(handle))) - 1
            with open(os.path.join(self.out_dir(), "11_not_read.csv"),
                      encoding="utf-8-sig", newline="") as handle:
                items = [r["item"] for r in csv.DictReader(handle)]
            return safe, summary, items

        sub = f"{os.path.join(self.cats, 'sub')} (could not be listed)"
        late_cause = f"{late} (appeared since the catalogs scan)"
        with self.subTest("no new catalog"):
            self.assertEqual(reported()[0], 1)
        with self.subTest("a new catalog that is excluded does not limit coverage"):
            synth.make_catalog(late, [{"root": root, "folder": "shoot-a/", "base": "IMG_0002"}])
            self.write_config({**self.config, "excluded_catalogs": [late]})
            safe, summary, items = reported()
            self.assertEqual((safe, "appeared since" in summary, items), (1, False, []))
        with self.subTest("a new catalog limits coverage and holds back the file"):
            self.write_config(self.config)
            safe, summary, items = reported()
            self.assertEqual(safe, 0)
            self.assertIn(f"- {late_cause}", summary)
            self.assertEqual(items, [late_cause])
        with self.subTest("a folder that cannot be listed now"):
            os.remove(late)
            safe, summary, items = reported(scandir=unlistable)
            self.assertEqual(safe, 0)
            self.assertIn(f"- {sub}", summary)
            self.assertEqual(items, [sub])
        with self.subTest("a catalog root not connected now"):
            empty = os.path.join(self.top, "cats-empty")
            self.assertNotEqual(paths.norm(empty), paths.norm(self.cats))
            os.makedirs(empty)
            self.write_config({**self.config, "catalog_roots": [self.cats, empty]})
            for step in ("catalogs", "inventory", "hash"):
                self.assertEqual(self.run_cli(step)[0], 0)
            self.assertFalse(any(paths.norm(r[0]).startswith(paths.norm(empty) + "/")
                                 for r in self.rows("SELECT source_path FROM catalog")))
            safe, summary, items = reported()
            self.assertEqual((safe, items), (1, []))
            self.assertIn("## 11. Not read (11_not_read.csv)\n\nRows: 0\n", summary)
            away = empty + "-away"
            os.rename(empty, away)
            try:
                safe, summary, items = reported()
                self.assertEqual(safe, 0)
                self.assertIn(f"- {empty} (not connected now)", summary)
                self.assertIn("## 11. Not read (11_not_read.csv)\n\nRows: 1\n", summary)
                self.assertEqual(items, [f"{empty} (not connected now)"])
            finally:
                os.rename(away, empty)
            safe, summary, items = reported()
            self.assertEqual((safe, items), (1, []))
            self.assertIn("## 11. Not read (11_not_read.csv)\n\nRows: 0\n", summary)

    def test_catalogs_prints_how_many_are_unreadable(self):
        """GIVEN one unreadable catalog alongside a valid catalog,
        WHEN catalogs runs,
        THEN stdout reports the unreadable or partial count (Rule 5)."""
        synth.make_unreadable(os.path.join(self.cats, "bad.lrcat"))
        self.assertEqual(self.run_cli("catalogs")[0], 0)
        self.assertIn("(1 unreadable or partial)", self.stdout)

    def test_catalogs_prints_each_catalog_unreadable_in_this_run_and_why_and_none_from_an_earlier_run(self):
        """GIVEN unreadable catalogs across consecutive catalogs runs,
        WHEN each run executes,
        THEN stdout lists only the current run's unreadable catalogs and their failure reasons (Rule 5)."""
        earlier = os.path.join(self.cats, "bad.lrcat")
        synth.make_unreadable(earlier)
        other = os.path.join(self.top, "other")
        os.makedirs(other)
        self.write_config({**self.config, "catalog_roots": [self.cats, other]})
        self.assertEqual(self.run_cli("catalogs")[0], 0)
        first = self.stdout.splitlines()
        self.assertEqual(len(first), 2)
        self.assertTrue(first[1].startswith(f"unreadable: {earlier}: SQLite cannot read"))

        self.write_config({**self.config, "catalog_roots": [other]})
        self.assertEqual(self.run_cli("catalogs")[0], 0)
        self.assertNotIn("unreadable:", self.stdout)

        self.write_config(self.config)
        os.remove(earlier)  # gone in the second run, which holds two unreadable catalogs for different reasons
        garbage, unlucky = os.path.join(self.cats, "ugly.lrcat"), os.path.join(self.cats, "worse.lrcat")
        synth.make_unreadable(garbage)
        synth.make_unreadable(unlucky)
        copy = shutil.copyfile

        def copy_but_not_worse(source, target, **kwargs):
            if os.path.basename(source) == "worse.lrcat":
                raise OSError("disk full")
            return copy(source, target, **kwargs)

        with mock.patch("shutil.copyfile", side_effect=copy_but_not_worse):
            self.assertEqual(self.run_cli("catalogs")[0], 0)
        header, *printed = self.stdout.splitlines()
        self.assertEqual(header, "catalogs stored: 3 (2 unreadable or partial)")
        self.assertEqual(len(printed), 2)
        self.assertTrue(printed[0].startswith(f"unreadable: {garbage}: SQLite cannot read"), printed[0])
        self.assertEqual(printed[1], f"unreadable: {unlucky}: copying the catalog failed: disk full")

    def test_report_summary_holds_the_reason_a_catalog_was_unreadable(self):
        """GIVEN an unreadable catalog with a stored failure reason,
        WHEN report runs,
        THEN summary.md includes the stored reason under coverage limits (Rule 5)."""
        bad = os.path.join(self.cats, "bad.lrcat")
        synth.make_unreadable(bad)
        for step in ("catalogs", "inventory", "hash"):
            self.assertEqual(self.run_cli(step)[0], 0)
        (reason,) = self.rows("SELECT reason FROM catalog WHERE status = 'unreadable'")[0]
        self.assertTrue(reason)
        self.assertEqual(self.run_cli("report"), (0, ""))
        with open(os.path.join(self.out_dir(), "summary.md"), encoding="utf-8") as handle:
            self.assertIn(f"unreadable (limits coverage): {reason}", handle.read())

    def test_stale_or_owner_excluded_catalog_blocks_safe_candidates(self):
        """GIVEN an identical unrecorded twin whose keeper catalog becomes stale or excluded,
        WHEN the full pipeline runs,
        THEN safe candidates drop from 1 to 0 (Rules 3, 5, 13)."""
        # a byte-identical unrecorded twin of the recorded IMG_0001.ARW
        with open(os.path.join(self.lib, "shoot-a", "IMG_0002.ARW"), "wb") as handle:
            handle.write(b"a" * 100)
        gone = types.SimpleNamespace(st_size=-1, st_mtime_ns=-1)

        def stale(path, **kwargs):
            return gone if str(path).endswith(".lrcat") else os.stat(path, **kwargs)

        cases = (("fresh", {}, os.stat, 1),
                 ("stale catalog (rule 3/13, C-26)", {}, stale, 0),
                 ("owner-excluded catalog records are ignored (C-45)",
                  {"excluded_catalogs": [self.catalog]}, os.stat, 0))
        for name, change, stat, expected in cases:
            with self.subTest(name):
                self.write_config({**self.config, **change})
                self.run_all(stat=stat)
                path = os.path.join(self.out_dir(), "03_safe_candidates.csv")
                with open(path, encoding="utf-8-sig", newline="") as handle:
                    self.assertEqual(len(list(csv.reader(handle))) - 1, expected)

    def test_owner_excluded_catalog_does_not_make_a_pair_an_own_photo_pair(self):
        """GIVEN a RAW+JPEG pair whose JPEG is catalogued as its own photo,
        WHEN the catalog is excluded via excluded_catalogs,
        THEN own_photo_pairs drops from 1 to 0 (Rules 3, 12)."""
        # IMG_0001.JPG is catalogued as its own photo next to IMG_0001.ARW (C-56)
        root = self.lib.replace("\\", "/") + "/"
        with open(os.path.join(self.lib, "shoot-a", "IMG_0001.JPG"), "wb") as handle:
            handle.write(b"j" * 10)
        os.remove(self.catalog)
        synth.make_catalog(self.catalog, [{"root": root, "folder": "shoot-a/", "base": "IMG_0001"},
                                          {"root": root, "folder": "shoot-a/", "base": "IMG_0001",
                                           "ext": "JPG"}])
        for excluded, expected in (([], "1"), ([self.catalog], "0")):
            with self.subTest(excluded=excluded):
                self.write_config({**self.config, "excluded_catalogs": excluded})
                self.run_all()
                path = os.path.join(self.out_dir(), "06_raw_jpeg_pairs.csv")
                with open(path, encoding="utf-8-sig", newline="") as handle:
                    rows = list(csv.DictReader(handle))
                self.assertEqual([r["own_photo_pairs"] for r in rows], [expected])

    def test_pair_rows_say_coverage_is_incomplete_when_a_catalog_is_unreadable(self):
        """GIVEN a RAW+JPEG pair alongside an unreadable catalog,
        WHEN report runs with and without excluding the unreadable catalog,
        THEN how_decided notes incomplete coverage only while it remains unexcluded (Rules 5, 12)."""
        with open(os.path.join(self.lib, "shoot-a", "IMG_0001.JPG"), "wb") as handle:
            handle.write(b"j" * 10)
        bad = os.path.join(self.cats, "bad.lrcat")
        synth.make_unreadable(bad)
        for excluded, expected in (([], True), ([bad], False)):
            with self.subTest(unreadable_excluded=bool(excluded)):
                self.write_config({**self.config, "excluded_catalogs": excluded})
                self.run_all()
                path = os.path.join(self.out_dir(), "06_raw_jpeg_pairs.csv")
                with open(path, encoding="utf-8-sig", newline="") as handle:
                    rows = list(csv.DictReader(handle))
                self.assertEqual(len(rows), 1)
                self.assertEqual(classify.NOT_RECORDED in rows[0]["how_decided"], expected)

    def test_base_that_is_a_root_is_refused_before_anything_is_created(self):
        """GIVEN --base equal to a configured library, backup, or catalog root in any spelling,
        WHEN catalogs or report runs,
        THEN it exits 2 naming the root and creates no output (Rule 14)."""
        original_base = self.base
        self.addCleanup(setattr, self, "base", original_base)
        stray = os.path.join(original_base, "stray")
        shoot_a = os.path.join(self.lib, "shoot-a")
        backup_x = os.path.join(self.backup, "x")
        for base, key, change, root in (
                (self.lib, "library_roots", {}, self.lib),
                (self.backup, "backup_roots", {}, self.backup),
                (self.cats, "catalog_roots", {}, self.cats),
                (original_base, "catalog_roots", {"catalog_roots": [stray]}, stray),
                (self.lib, "library_roots", {"library_roots": [shoot_a]}, shoot_a),
                (self.backup, "backup_roots", {"backup_roots": [backup_x]}, backup_x)):
            with self.subTest(base=base, key=key, root=root):
                self.base = base
                self.write_config({**self.config, **change})
                for step in ("catalogs", "report"):
                    code, err = self.run_cli(step)
                    self.assertEqual(code, 2)
                    self.assertIn(f"{key}: root {root} ", err)
                self.assertEqual(sorted(os.listdir(os.path.join(base, "work"))), ["config.json"])
                self.assertFalse(os.path.exists(self.out_dir()))

        self.base = self.lib
        spellings = {"trailing separator": self.lib + os.sep}
        if os.name == "nt":
            spellings["other case"] = self.lib.upper()
            spellings["forward slashes"] = self.lib.replace("\\", "/")
        for name, spelled in spellings.items():
            with self.subTest(name):
                self.write_config({**self.config, "library_roots": [spelled]})
                code, err = self.run_cli("catalogs")
                self.assertEqual(code, 2)
                self.assertIn("library_roots", err)
                self.assertIn(spelled, err)
                self.assertFalse(os.path.exists(self.out_dir()))


class OpenModeFixture(CliFixture):
    def prepare(self):
        self.arch1 = os.path.join(self.top, "arch1")
        self.arch2 = os.path.join(self.top, "arch2")
        os.makedirs(self.arch1, exist_ok=True)
        os.makedirs(self.arch2, exist_ok=True)
        self.write_config({**self.config, "archive_roots": [self.arch1, self.arch2]})
        self.list_path = os.path.join(self.base, "out", "reject-removal-list.csv")
        os.makedirs(os.path.dirname(self.list_path), exist_ok=True)
        list_bytes = b"source,bytes,mtime_ns,sidecars,sidecar_bytes,dest_1,dest_2,twin\n"
        with open(self.list_path, "wb") as handle:
            handle.write(list_bytes)
        self.list_sha = mover_list.list_sha256(list_bytes)
        journal_dir = os.path.join(self.base, "work", "journal")
        os.makedirs(journal_dir, exist_ok=True)
        with open(os.path.join(journal_dir, f"mover-{BATCH}.jsonl"), "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps({"event": "start", "op": "stage", "batch": BATCH}) + "\n")
        src = os.path.join(self.lib, "shoot-a", "IMG_0001.ARW")
        dst = os.path.join(self.arch1, "shoot-a", "IMG_0001.ARW")
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as handle:
            handle.write(b"a" * 100)
        self.manifest = os.path.join(self.top, "manifest.csv")
        with open(self.manifest, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("source,dest,bytes,mtime_ns,action,sha256\n")
            st = os.stat(src)
            handle.write(f"{src},{dst},{st.st_size},{st.st_mtime_ns},copy,\n")

    def command_argv(self):
        return {
            "catalogs": ("catalogs",),
            "inventory": ("inventory",),
            "hash": ("hash",),
            "verify": ("verify", self.lib),
            "report": ("report",),
            "rejects": ("rejects",),
            "copies": ("copies",),
            "backup-plan": ("backup-plan",),
            "stage": ("stage", self.list_path, "--approved-sha256", self.list_sha),
            "purge": ("purge", BATCH),
            "backup-run": ("backup-run", self.manifest),
            "backup-verify": ("backup-verify", self.manifest),
            "undo": ("undo", BATCH),
        }

    def db_bytes(self):
        with open(os.path.join(self.base, "work", "lrclean.sqlite"), "rb") as handle:
            return handle.read()

    def make_older_db(self):
        db = os.path.join(self.base, "work", "lrclean.sqlite")
        conn = store.connect(db)
        conn.close()
        synth.downgrade_image_table(db)

    def _record_db_opens(self, *argv, **kwargs):
        calls = []
        real_connect, real_open = store.connect, store.open_existing
        with mock.patch.object(cli_common.store, "connect",
                               side_effect=lambda p: calls.append(("connect", None)) or real_connect(p)), \
             mock.patch.object(cli_common.store, "open_existing",
                               side_effect=lambda p, *, read_only: calls.append(("open_existing", read_only)) or real_open(p, read_only=read_only)):
            code, err = self.run_cli(*argv, **kwargs)
        return code, err, calls

class OpenModeTests(OpenModeFixture, CliCase):
    def test_command_open_mode_map_routes_every_command_correctly(self):
        """GIVEN all commands and the five whose database opens at dispatch,
        WHEN each runs against an older database and a current database,
        THEN each uses its intended mode and only catalogs upgrades the older database."""
        expected_modes = {
            "catalogs": "create",
            "inventory": "write",
            "hash": "write",
            "verify": "write",
            "report": "read",
            "rejects": "read",
            "copies": "read",
            "backup-plan": "read",
            "stage": "read",
            "purge": "read",
            "backup-run": "none",
            "backup-verify": "none",
            "undo": "none",
        }
        dispatch_commands = ("inventory", "hash", "verify", "report", "backup-plan")
        self.assertEqual(cli._OPEN_MODE, {cmd: expected_modes[cmd] for cmd in dispatch_commands})

        def volumes(path):
            return path

        for cmd, mode in expected_modes.items():
            with self.subTest(phase="older", cmd=cmd, mode=mode), fresh_cli(OpenModeFixture) as fx:
                fx.prepare()
                argvs = fx.command_argv()
                fx.make_older_db()
                before = fx.db_bytes()
                code, err, calls = fx._record_db_opens(*argvs[cmd], volume_of=volumes)
                if mode == "create":
                    self.assertEqual((code, err), (0, ""))
                    self.assertEqual(calls, [("connect", None)])
                    self.assertIn("settings", [r[1] for r in fx.rows('PRAGMA table_info("image")')])
                elif mode in ("write", "read"):
                    self.assertEqual(code, 4, err)
                    self.assertIn("made by an older lrclean", err)
                    self.assertEqual(fx.db_bytes(), before)
                    self.assertEqual(calls, [("open_existing", mode == "read")])
                else:
                    self.assertEqual(calls, [])
                    self.assertEqual(fx.db_bytes(), before)

            with self.subTest(phase="current", cmd=cmd, mode=mode), fresh_cli(OpenModeFixture) as fx:
                fx.prepare()
                argvs = fx.command_argv()
                self.assertEqual(fx.run_cli("catalogs")[0], 0)
                self.assertEqual(fx.run_cli("inventory")[0], 0)
                _code, _err, calls = fx._record_db_opens(*argvs[cmd], volume_of=volumes)
                expected = {
                    "create": [("connect", None)],
                    "write": [("open_existing", False)],
                    "read": [("open_existing", True)],
                    "none": [],
                }[mode]
                self.assertEqual(calls, expected)


class RootLinkTests(CliCase):
    def _linked_config(self, fx, key, value, *extra_arch):
        arch2 = os.path.join(fx.top, "arch2")
        os.makedirs(arch2, exist_ok=True)
        cfg = {**fx.config}
        if extra_arch:
            for path in extra_arch:
                os.makedirs(path, exist_ok=True)
            cfg["archive_roots"] = [arch2, *extra_arch]
        if key == "photo_root":
            cfg[key] = value
        elif key == "archive_roots":
            cfg[key] = [value, arch2]
        else:
            cfg[key] = [value]
        return cfg

    def _assert_plain_junction(self, fx, key, argv, get_target):
        arch_real = os.path.join(fx.top, "arch-real")
        os.makedirs(arch_real, exist_ok=True)
        target = get_target(fx) if get_target else arch_real
        link = os.path.join(fx.top, f"link-{key}")
        synth.make_junction(self, link, target)
        fx.write_config(self._linked_config(fx, key, link, arch_real))
        code, err = fx.run_cli(*argv, volume_of=lambda path: path)
        self.assertEqual(code, 2, err)
        for expected in (key, link, target):
            self.assertIn(expected, err)
        self.assertFalse(os.path.exists(os.path.join(fx.base, "work", "lrclean.sqlite")))
        self.assertFalse(os.path.exists(fx.out_dir()))

    def test_a_plain_junction_is_refused_for_every_configured_root_key(self):
        """GIVEN a directory junction configured for any of the five root keys,
        WHEN a command that reads that key runs,
        THEN it exits 2 naming the key, link, and target without opening the database or writing out/."""
        cases = (
            ("library_roots", ("catalogs",), lambda fx: fx.lib),
            ("backup_roots", ("inventory",), lambda fx: fx.backup),
            ("catalog_roots", ("catalogs",), lambda fx: fx.cats),
            ("photo_root", ("report",), lambda fx: fx.lib),
            ("archive_roots", ("backup-plan",), None),
        )
        for key, argv, get_target in cases:
            with self.subTest(key=key), fresh_cli() as fx:
                self._assert_plain_junction(fx, key, argv, get_target)
        # Positive control: plain folders succeed
        self.assertEqual(self.run_cli("catalogs"), (0, ""))

    def _assert_linked_spelling(self, fx, key, argv, kind):
        target = os.path.join(fx.top, f"target-{key}-{kind}")
        link = os.path.join(fx.top, f"link-{key}-{kind}")
        os.makedirs(target)
        synth.make_junction(self, link, target)
        if kind == "dangling":
            os.rmdir(target)
        configured = link + os.sep if kind == "trailing_sep" else link
        fx.write_config(self._linked_config(fx, key, configured, os.path.join(fx.top, "arch3")))

        patch_ctx = contextlib.nullcontext()
        if kind == "volume_target":
            vol_target = r"\\?\Volume{12345678-0000-0000-0000-000000000001}\\"
            patch_ctx = mock.patch("lrclean.mover_gate.os.readlink", return_value=vol_target)
        elif kind == "unreadable":
            patch_ctx = mock.patch("lrclean.mover_gate.os.readlink", side_effect=OSError("denied"))
        with patch_ctx:
            code, err = fx.run_cli(*argv, volume_of=lambda path: path)
        self.assertEqual(code, 2, err)
        self.assertIn(key, err)
        self.assertIn(configured, err)
        expected = {
            "dangling": (target,),
            "volume_target": ("Volume{", "give the drive a letter and configure that"),
            "unreadable": ("points somewhere that cannot be read",),
            "trailing_sep": (target,),
        }[kind]
        for text in expected:
            self.assertIn(text, err)
        if kind == "dangling":
            self.assertNotIn("not connected", err)
        self.assertFalse(os.path.exists(os.path.join(fx.base, "work", "lrclean.sqlite")))

    def test_linked_root_spellings_are_refused_for_required_key_and_archive_roots(self):
        """GIVEN dangling junction, volume-GUID target, unreadable target, and trailing-separator spellings,
        WHEN catalog_roots or archive_roots holds the link,
        THEN exit 2 names the key, link, and target or guidance without creating a database."""
        for key, argv in (("catalog_roots", ("catalogs",)), ("archive_roots", ("backup-plan",))):
            for kind in ("dangling", "volume_target", "unreadable", "trailing_sep"):
                with self.subTest(key=key, kind=kind), fresh_cli() as fx:
                    self._assert_linked_spelling(fx, key, argv, kind)

    def test_symlink_configured_root_is_refused_for_required_key_and_archive_roots(self):
        """GIVEN a directory symbolic link configured as catalog_roots or archive_roots,
        WHEN a command reading that root runs,
        THEN it exits 2 naming the key, link, and target."""
        for key, argv in (("catalog_roots", ("catalogs",)), ("archive_roots", ("backup-plan",))):
            with self.subTest(key=key), fresh_cli() as fx:
                target = os.path.join(fx.top, f"sym-target-{key}")
                link = os.path.join(fx.top, f"sym-link-{key}")
                os.makedirs(target)
                try:
                    os.symlink(target, link, target_is_directory=True)
                except OSError as exc:
                    self.skipTest(f"creating a symbolic link is not permitted here: {exc}")
                self.addCleanup(lambda p=link: os.rmdir(p) if os.path.exists(p) else None)
                fx.write_config(self._linked_config(fx, key, link))

                code, err = fx.run_cli(*argv, volume_of=lambda path: path)
                self.assertEqual(code, 2, err)
                for expected in (key, link, target):
                    self.assertIn(expected, err)
                self.assertFalse(os.path.exists(os.path.join(fx.base, "work", "lrclean.sqlite")))

    def test_rule33_undo_runs_with_a_linked_required_root_that_every_other_command_refuses(self):
        """GIVEN a junction configured as catalog_roots and a batch journal with a start line,
        WHEN undo and then inventory run,
        THEN undo exits 0, so a batch can always go back, and inventory exits 2 naming the link (Rules 15, 33)."""
        link = os.path.join(self.top, "cats-link")
        synth.make_junction(self, link, self.cats)
        self.write_config({**self.config, "catalog_roots": [link]})
        journal = os.path.join(self.base, "work", "journal", f"mover-{BATCH}.jsonl")
        os.makedirs(os.path.dirname(journal))
        with open(journal, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps({"event": "start", "op": "stage", "batch": BATCH}) + "\n")
        self.assertEqual(self.run_cli("undo", BATCH), (0, ""))
        code, err = self.run_cli("inventory")
        self.assertEqual((code, "catalog_roots" in err, link in err), (2, True, True))

    def test_rule33_a_linked_required_root_is_refused_before_a_linked_tool_folder(self):
        """GIVEN a junction configured as catalog_roots and another at the tool folder's out,
        WHEN stage or purge runs,
        THEN exit 2 names the configured root, and the tool folder once the root is real (Rules 33, 38)."""
        root_link, tool_link = os.path.join(self.top, "cats-link"), self.out_dir()
        self.assertNotEqual(root_link, tool_link)
        elsewhere = os.path.join(self.top, "elsewhere")
        os.makedirs(elsewhere)
        synth.make_junction(self, root_link, self.cats)
        synth.make_junction(self, tool_link, elsewhere)
        for argv in (("stage", os.path.join(self.top, "absent.csv"), "--approved-sha256", "0" * 64), ("purge", BATCH)):
            for roots, named, unnamed in (([root_link], root_link, tool_link), ([self.cats], tool_link, root_link)):
                with self.subTest(argv[0], roots=roots):
                    self.write_config({**self.config, "catalog_roots": roots})
                    code, err = self.run_cli(*argv)
                    self.assertEqual((code, named in err, unnamed in err), (2, True, False), err)

    def test_commands_that_do_not_read_archive_roots_run_with_linked_archive_root(self):
        """GIVEN a junction configured in archive_roots,
        WHEN catalogs, inventory, hash, report, and verify run,
        THEN all five succeed because none reads archive_roots."""
        arch_real = os.path.join(self.top, "arch-real")
        arch_link = os.path.join(self.top, "arch-link")
        arch2 = os.path.join(self.top, "arch2")
        os.makedirs(arch_real)
        os.makedirs(arch2)
        synth.make_junction(self, arch_link, arch_real)
        self.write_config({**self.config, "archive_roots": [arch_link, arch2]})
        for argv in (("catalogs",), ("inventory",), ("hash",), ("report",), ("verify", self.lib)):
            with self.subTest(cmd=argv[0]):
                code, err = self.run_cli(*argv)
                self.assertEqual((code, err), (0, ""))


class LongToolFolderTests(CliFixture, unittest.TestCase):
    """Commands run from a 245-character tool folder, where their files need the extended path prefix (#21)."""

    def setUp(self):
        self.top = synth.long_tree(self)
        self.base = synth.tool_folder(self.top, 245)
        self.assertEqual(len(self.base), 245)

    def test_every_command_up_to_the_removal_lists_runs_from_a_tool_folder_of_245_characters(self):
        """GIVEN a synthetic library, catalogs, archives and backup folder under short paths and a tool folder whose
        path has 245 characters,
        WHEN catalogs, inventory, hash, report twice, verify, backup-plan, backup-run, backup-verify, rejects and
        copies run through cli.main,
        THEN each exits 0 and both removal lists are written in the long out folder (#21)."""
        photos = os.path.join(self.top, "photos")
        cats = os.path.join(self.top, "cats")
        backup = os.path.join(self.top, "backup")
        archives = [os.path.join(self.top, "archive-1"), os.path.join(self.top, "archive-2")]
        synth.make_tree(photos, {"shoot-a/IMG_0001.ARW": b"1" * 101,
                                 "other/IMG_0001.ARW": b"1" * 101,
                                 "shoot-a/IMG_0002.ARW": b"2" * 102,
                                 "other/IMG_0002.ARW": b"2" * 102})
        synth.make_tree(backup, {"2024/IMG_0900.ARW": b"o" * 90})
        os.makedirs(cats)
        for archive in archives:
            os.makedirs(archive)
        live = os.path.join(cats, "live.lrcat")
        shoot = os.path.join(cats, "shoot-a.lrcat")
        root = photos.replace("\\", "/") + "/"

        def entry(name, pick):
            return {"root": root, "root_relative": None, "folder": "shoot-a/", "base": name, "ext": "ARW",
                    "sidecars": "", "pick": pick, "developed": None, "developed_ex": -1.0}

        synth.make_catalog(live, [entry("IMG_0001", 0.0)])
        synth.make_catalog(shoot, [entry("IMG_0001", 0.0), entry("IMG_0002", -1.0)])
        self.write_config({"library_roots": [photos], "backup_roots": [backup], "catalog_roots": [cats],
                           "photo_root": photos, "group_depth": 1, "exclude": [], "live_catalog": live,
                           "old_states": [], "excluded_catalogs": [], "archive_roots": archives})

        reject_list = os.path.join(self.base, "out", "reject-removal-list.csv")
        copy_list = os.path.join(self.base, "out", "copy-removal-list.csv")
        self.assertGreaterEqual(len(reject_list), 260)
        manifest1 = os.path.join(self.base, "out", "backup-manifest-1.csv")
        manifest2 = os.path.join(self.base, "out", "backup-manifest-2.csv")

        def volume_of(path):
            for number, archive in enumerate(archives, start=2):
                if paths.is_inside(path, archive):
                    return str(number)
            return "1"

        commands = [("catalogs",), ("inventory",), ("hash",), ("report",), ("report",), ("verify", photos),
                    ("backup-plan",), ("backup-run", manifest1, "--apply"), ("backup-run", manifest2, "--apply"),
                    ("backup-verify", manifest1), ("backup-verify", manifest2), ("rejects",), ("copies",)]
        for argv in commands:
            with self.subTest(argv=argv):
                code, err = self.run_cli(*argv, volume_of=volume_of, free_bytes=lambda path: 10**12)
                self.assertEqual((code, err), (0, ""), argv)

        with open(paths.fs_path(reject_list), encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        rejected = os.path.join(photos, "shoot-a", "IMG_0002.ARW")
        self.assertEqual([paths.norm(row["source"]) for row in rows], [paths.norm(rejected)])
        with open(paths.fs_path(copy_list), encoding="utf-8-sig", newline="") as handle:
            copies = list(csv.DictReader(handle))
        expected_copies = (os.path.join(photos, "other", "IMG_0001.ARW"),
                           os.path.join(photos, "other", "IMG_0002.ARW"))
        self.assertEqual(sorted(paths.norm(row["source"]) for row in copies),
                         sorted(paths.norm(path) for path in expected_copies))
        self.assertTrue(os.path.exists(paths.fs_path(os.path.join(self.base, "out", "summary.md"))))

    def test_undo_applies_from_a_tool_folder_of_245_characters(self):
        """GIVEN a photo staged by hand under a tool folder whose path has 245 characters, with its journal,
        WHEN undo <batch> --apply runs through cli.main,
        THEN it exits 0, the photo is back at its original path with its bytes and the staged file is gone (#21)."""
        photos = os.path.join(self.top, "photos")
        original = os.path.join(photos, "shoot-a", "IMG_0001.ARW")
        data = b"xyz"
        synth.make_tree(photos, {"shoot-a/IMG_0001.ARW": data})
        self.write_config({"library_roots": [photos], "backup_roots": [], "catalog_roots": [],
                           "photo_root": photos, "group_depth": 1, "exclude": [], "live_catalog": None,
                           "old_states": [], "excluded_catalogs": []})
        staged = mover_files.staged_path(self.base, BATCH, original)
        os.makedirs(paths.fs_path(os.path.dirname(staged)), exist_ok=True)
        os.rename(original, paths.fs_path(staged))
        st = os.stat(paths.fs_path(staged))
        journal = os.path.join(self.base, "work", "journal", f"mover-{BATCH}.jsonl")
        os.makedirs(paths.fs_path(os.path.dirname(journal)), exist_ok=True)
        facts = {"row": 0, "original": original, "bytes": 3, "mtime_ns": st.st_mtime_ns, "file_index": st.st_ino}
        lines = [{"event": "start", "op": "stage", "batch": BATCH},
                 {"event": "begin", "op": "stage", "kind": "reject", "staged": staged, "sha256": "0" * 64,
                  "dests": [], "twin": "", "twin_sha256": "", "family": 1, **facts},
                 {"event": "end", "op": "stage", "state": "staged", **facts}]
        with open(paths.fs_path(journal), "w", encoding="utf-8", newline="\n") as handle:
            handle.write("".join(json.dumps(line) + "\n" for line in lines))
        self.assertGreaterEqual(len(journal), 260)
        self.assertGreaterEqual(len(staged), 260)
        code, err = self.run_cli("undo", BATCH, "--apply")
        self.assertEqual((code, err), (0, ""))
        with open(paths.fs_path(original), "rb") as handle:
            self.assertEqual(handle.read(), data)
        self.assertFalse(os.path.exists(paths.fs_path(staged)))


if __name__ == "__main__":
    unittest.main()

import ast
import contextlib
import copy
import dataclasses
import importlib
import importlib.util
import io
import json
import os
import pkgutil
import shutil
import tempfile
import tomllib
import unittest
from unittest import mock

import synth
from lrclean import (catalog_views, catalogs, classify, cli, hashing, inventory, paths, report,
                     report_build, scan_state, store)
from lrclean.config import Config

NOW = "2026-02-03T04:05:06Z"


def _make_world(top: str, *, include_second_lib: bool = False):
    """Create a synthetic library, backup, shoot root, and catalogs under `top`."""
    lib = os.path.join(top, "lib")
    backup = os.path.join(top, "backup")
    cats = os.path.join(top, "cats")
    photos = os.path.join(lib, "photos")
    base = os.path.join(lib, "tool")
    shoot_src = os.path.join(top, "shoot-src")
    os.makedirs(shoot_src)
    os.makedirs(cats)
    synth.make_tree(photos, {
        "shoot-a/IMG_0001.ARW": b"a" * 200,
        "other/IMG_0001.ARW": b"a" * 200,
        "pairs/IMG_0100.ARW": b"p" * 120,
        "pairs/IMG_0100.JPG": b"q" * 40,
    })
    synth.make_tree(lib, {"loose/IMG_0200.JPG": b"l" * 60})
    synth.make_tree(backup, {"2024/IMG_0001.ARW": b"a" * 200})

    lib_root_str = lib.replace("\\", "/") + "/"
    shoot_src_str = shoot_src.replace("\\", "/") + "/"
    live_cat = os.path.join(cats, "live.lrcat")
    shoot_cat = os.path.join(cats, "shoot-a.lrcat")
    broken_cat = os.path.join(cats, "broken.lrcat")

    synth.make_catalog(shoot_cat, [
        {"root": shoot_src_str, "root_relative": None, "folder": "day1/", "base": "IMG_0001"},
    ])
    synth.make_catalog(live_cat, [
        {"root": lib_root_str, "root_relative": None, "folder": "photos/shoot-a/", "base": "IMG_0001"},
        {"root": "Z:/unscanned/", "root_relative": None, "folder": "gone/", "base": "IMG_0900"},
    ])
    synth.make_unreadable(broken_cat)

    library_roots = [lib]
    if include_second_lib:
        lib2 = os.path.join(top, "lib2")
        synth.make_tree(lib2, {"shoot-b/IMG_0003.ARW": b"b" * 100})
        library_roots.append(lib2)

    config = {
        "library_roots": library_roots,
        "backup_roots": [backup],
        "catalog_roots": [cats],
        "photo_root": photos,
        "group_depth": 1,
        "exclude": [],
        "live_catalog": live_cat,
        "old_states": [],
        "excluded_catalogs": [broken_cat],
    }
    os.makedirs(os.path.join(base, "work"), exist_ok=True)
    with open(os.path.join(base, "work", "config.json"), "w", encoding="utf-8", newline="\n") as handle:
        json.dump(config, handle)

    return {
        "lib": lib,
        "backup": backup,
        "cats": cats,
        "photos": photos,
        "base": base,
        "shoot_src": shoot_src,
        "shoot_src_orig": shoot_src_str,
        "live_cat": live_cat,
        "shoot_cat": shoot_cat,
        "broken_cat": broken_cat,
        "config": config,
    }


def _report_config(world: dict) -> Config:
    """Build a `Config` from a synthetic `world` dict."""
    return Config(**world["config"], archive_roots=None)


def _populate_db(world: dict, *, do_inventory: bool = True, do_hash: bool = True):
    """Open the work SQLite DB and run catalogs, inventory, and hash directly without CLI."""
    conn = store.connect(os.path.join(world["base"], "work", "lrclean.sqlite"))
    cfg = world["config"]
    exclude = [*cfg["exclude"], world["base"]]
    catalogs.scan_catalogs(
        conn,
        catalog_roots=cfg["catalog_roots"],
        own_dir=world["base"],
        exclude=exclude,
        work_dir=os.path.join(world["base"], "work"),
        live_catalog=cfg["live_catalog"],
        old_states=cfg["old_states"],
        processes=lambda: ["explorer.exe"],
        now=lambda: NOW,
    )
    if do_inventory:
        inventory.scan_files(
            conn,
            [*cfg["library_roots"], *cfg["backup_roots"]],
            catalog_roots=cfg["catalog_roots"],
            exclude=exclude,
            own_dir=world["base"],
            now=lambda: NOW,
            attrs_of=lambda path, st: 0,
        )
    if do_inventory and do_hash:
        hashing.hash_files(
            conn,
            library_roots=cfg["library_roots"],
            backup_roots=cfg["backup_roots"],
            now=lambda: NOW,
        )
    return conn


def _snapshot_dir(folder: str) -> dict[str, bytes]:
    """Read all files in `folder` as `{filename: bytes}`."""
    out: dict[str, bytes] = {}
    for name in sorted(os.listdir(folder)):
        with open(os.path.join(folder, name), "rb") as handle:
            out[name] = handle.read()
    return out


class ReportBuildTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.top = self._tmp.name

    def test_build_report_returns_all_sections_without_writing_or_printing(self):
        """GIVEN a scanned and hashed library database with no out/ folder,
        WHEN build_report runs directly without cli.main,
        THEN it returns ReportResult with all 11 sections, coverage, and limits without writing files or printing to stdout/stderr."""
        world = _make_world(self.top)
        conn = _populate_db(world)
        self.addCleanup(conn.close)
        out_dir = os.path.join(world["base"], "out")
        self.assertFalse(os.path.exists(out_dir))

        def exists(path: str) -> bool:
            if paths.norm(path).startswith("z:"):
                return False
            return os.path.exists(path)

        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = report_build.build_report(
                conn,
                _report_config(world),
                world["base"],
                stat=os.stat,
                exists=exists,
                scandir=os.scandir,
                now=lambda: NOW,
            )

        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")
        self.assertFalse(os.path.exists(out_dir))
        self.assertEqual(os.listdir(world["base"]), ["work"])
        self.assertIsInstance(result, report_build.ReportResult)
        self.assertEqual(set(result.sections.keys()), set(range(1, 12)))
        self.assertEqual(result.limits, report_build.LIMITS)
        self.assertEqual(set(result.coverage.keys()), {"roots", "catalogs", "limiting", "generated", "scans"})
        self.assertEqual(result.coverage["generated"], NOW)
        self.assertTrue(result.sections[1])
        self.assertTrue(result.sections[2])
        self.assertTrue(result.sections[3])
        self.assertTrue(result.sections[8])

    def test_build_report_preserves_observation_order(self):
        """GIVEN a library with a shoot catalog root and an unscanned-drive live record,
        WHEN build_report runs with recording seams,
        THEN observation happens in exact Q4 order: freshness, stale, unseen, coverage_of, now(), single classify.verdicts pass, section 2 exists probe, then section 8 drive_exists probe."""
        world = _make_world(self.top)
        conn = _populate_db(world)
        self.addCleanup(conn.close)

        events: list[tuple[str, object]] = []
        real_check_fresh = report_build._check_fresh
        real_stale = scan_state.stale_catalogs
        real_unseen = scan_state.unseen_catalogs
        real_cov = scan_state.coverage_of
        real_verdicts = classify.verdicts
        real_shoot = catalog_views.shoot_catalog_rows
        real_missing = catalog_views.missing_rows

        def rec_fresh(*args, **kwargs):
            events.append(("fresh", None))
            return real_check_fresh(*args, **kwargs)

        def rec_stale(*args, **kwargs):
            events.append(("stale", None))
            return real_stale(*args, **kwargs)

        def rec_unseen(*args, **kwargs):
            events.append(("unseen", None))
            return real_unseen(*args, **kwargs)

        def rec_cov(*args, **kwargs):
            events.append(("coverage_of", None))
            return real_cov(*args, **kwargs)

        def rec_now():
            events.append(("now", None))
            return NOW

        def rec_verdicts(*args, **kwargs):
            events.append(("verdicts", None))
            return real_verdicts(*args, **kwargs)

        def rec_shoot(*args, **kwargs):
            events.append(("section2_start", None))
            rows = real_shoot(*args, **kwargs)
            events.append(("section2_end", None))
            return rows

        def rec_missing(*args, **kwargs):
            events.append(("section8_start", None))
            rows = real_missing(*args, **kwargs)
            events.append(("section8_end", None))
            return rows

        def rec_exists(path: str) -> bool:
            events.append(("exists", path))
            if paths.norm(path).startswith("z:"):
                return False
            return False  # return False even for shoot_src so shoot_catalog_rows reflects the seam

        with (
            mock.patch.object(report_build, "_check_fresh", side_effect=rec_fresh),
            mock.patch.object(scan_state, "stale_catalogs", side_effect=rec_stale),
            mock.patch.object(scan_state, "unseen_catalogs", side_effect=rec_unseen),
            mock.patch.object(scan_state, "coverage_of", side_effect=rec_cov),
            mock.patch.object(classify, "verdicts", side_effect=rec_verdicts),
            mock.patch.object(catalog_views, "shoot_catalog_rows", side_effect=rec_shoot),
            mock.patch.object(catalog_views, "missing_rows", side_effect=rec_missing),
        ):
            result = report_build.build_report(
                conn,
                _report_config(world),
                world["base"],
                stat=os.stat,
                exists=rec_exists,
                scandir=os.scandir,
                now=rec_now,
            )

        self.assertEqual(
            [e for e in events if e[0] != "exists"],
            [
                ("fresh", None),
                ("stale", None),
                ("unseen", None),
                ("coverage_of", None),
                ("now", None),
                ("verdicts", None),
                ("section2_start", None),
                ("section2_end", None),
                ("section8_start", None),
                ("section8_end", None),
            ],
        )
        self.assertEqual(events.count(("verdicts", None)), 1)
        sec2_probes = events[events.index(("section2_start", None)) + 1 : events.index(("section2_end", None))]
        sec8_probes = events[events.index(("section8_start", None)) + 1 : events.index(("section8_end", None))]
        shoot_root_path = world["shoot_src_orig"].rstrip("/")
        self.assertIn(("exists", paths.fs_path(shoot_root_path)), sec2_probes)
        self.assertIn(("exists", "z:\\"), sec8_probes)
        by_cat = {r["catalog"]: r for r in result.sections[2]}
        self.assertIn(f"{shoot_root_path}=missing", by_cat[world["shoot_cat"]]["root_folders"])

    def test_coverage_now_passes_every_argument_on(self):
        """GIVEN patched unseen_catalogs and coverage_of returning a sentinel,
        WHEN scan_state.coverage_now runs with a distinct value for each argument,
        THEN the sentinel returns and each call receives exactly its arguments in order, so no argument
        (notably stat) can be dropped without failing a test."""
        sentinel = object()
        conn, scandir, stat = object(), object(), object()
        catalog_roots = ["cats-a"]
        excluded_catalogs = ["excluded-a"]
        own_dir = "own-a"
        exclude = ["exclude-a"]
        stale = ["stale-a"]
        self.assertEqual(
            len({catalog_roots[0], excluded_catalogs[0], own_dir, exclude[0], stale[0]}), 5
        )
        order = []

        def unseen_side_effect(*args, **kwargs):
            order.append("unseen")
            return ["u"], ["l"]

        def coverage_side_effect(*args, **kwargs):
            order.append("coverage_of")
            return sentinel

        with (
            mock.patch.object(scan_state, "unseen_catalogs", side_effect=unseen_side_effect) as unseen,
            mock.patch.object(scan_state, "coverage_of", side_effect=coverage_side_effect) as coverage,
        ):
            got = scan_state.coverage_now(
                conn,
                catalog_roots=catalog_roots,
                excluded_catalogs=excluded_catalogs,
                own_dir=own_dir,
                exclude=exclude,
                stale=stale,
                scandir=scandir,
                stat=stat,
            )
        self.assertIs(got, sentinel)
        unseen.assert_called_once_with(
            conn, catalog_roots=catalog_roots, own_dir=own_dir, exclude=exclude, scandir=scandir
        )
        coverage.assert_called_once_with(
            conn,
            catalog_roots=catalog_roots,
            excluded_catalogs=excluded_catalogs,
            stale=stale,
            unseen=["u"],
            unlisted=["l"],
            stat=stat,
        )
        self.assertEqual(order, ["unseen", "coverage_of"])

    def test_build_report_materializes_data_eagerly(self):
        """GIVEN a ReportResult returned by build_report,
        WHEN the shoot root, candidate files, and catalogs are deleted or modified on disk afterward,
        THEN result.sections and result.coverage already hold the observed values unchanged."""
        world = _make_world(self.top)
        conn = _populate_db(world)
        self.addCleanup(conn.close)

        def exists(path: str) -> bool:
            if paths.norm(path).startswith("z:"):
                return False
            return os.path.exists(path)

        result = report_build.build_report(
            conn,
            _report_config(world),
            world["base"],
            stat=os.stat,
            exists=exists,
            scandir=os.scandir,
            now=lambda: NOW,
        )
        snap_sections = copy.deepcopy(result.sections)
        snap_coverage = copy.deepcopy(result.coverage)
        snap_limits = copy.deepcopy(result.limits)

        for number in range(1, 12):
            self.assertIsInstance(result.sections[number], list)
            for row in result.sections[number]:
                self.assertIsInstance(row, dict)
        by_cat = {r["catalog"]: r for r in result.sections[2]}
        shoot_root_path = world["shoot_src_orig"].rstrip("/")
        self.assertIn(f"{shoot_root_path}=exists", by_cat[world["shoot_cat"]]["root_folders"])
        self.assertEqual(len(result.sections[3]), 1)

        shutil.rmtree(world["shoot_src"])
        os.remove(os.path.join(world["photos"], "other", "IMG_0001.ARW"))
        os.remove(world["shoot_cat"])

        self.assertEqual(result.sections, snap_sections)
        self.assertEqual(result.coverage, snap_coverage)
        self.assertEqual(result.limits, snap_limits)

    def test_build_report_freshness_refusals(self):
        """GIVEN missing library scan, catalogs-after-files, mixed inventory runs, a files scan without device
        numbers, or unmatched live_catalog/old_states,
        WHEN build_report runs,
        THEN ReportNotFresh is raised with note_old_report=False only for missing library scan and note_old_report=True for the rest."""
        with self.subTest("missing library scan"):
            sub = os.path.join(self.top, "missing_lib")
            world = _make_world(sub)
            conn = _populate_db(world, do_inventory=False)
            self.addCleanup(conn.close)
            with self.assertRaises(report_build.ReportNotFresh) as ctx:
                report_build.build_report(conn, _report_config(world), world["base"], now=lambda: NOW)
            self.assertIs(ctx.exception.note_old_report, False)
            self.assertIn("run inventory first", str(ctx.exception))
            self.assertIn(world["lib"], str(ctx.exception))

        with self.subTest("catalogs after files"):
            sub = os.path.join(self.top, "cat_after")
            world = _make_world(sub)
            conn = _populate_db(world)
            self.addCleanup(conn.close)
            # Even with an existing summary.md on disk, ReportNotFresh keeps note_old_report=True without formatting CLI note
            out_dir = os.path.join(world["base"], "out")
            os.makedirs(out_dir, exist_ok=True)
            with open(os.path.join(out_dir, "summary.md"), "w", encoding="utf-8", newline="\n") as handle:
                handle.write("# Coverage\n\nGenerated: 2026-01-01T00:00:00Z\n")
            cfg = world["config"]
            catalogs.scan_catalogs(
                conn,
                catalog_roots=cfg["catalog_roots"],
                own_dir=world["base"],
                exclude=[*cfg["exclude"], world["base"]],
                work_dir=os.path.join(world["base"], "work"),
                live_catalog=cfg["live_catalog"],
                old_states=cfg["old_states"],
                processes=lambda: ["explorer.exe"],
                now=lambda: NOW,
            )
            conn.execute('UPDATE "file" SET device = NULL')
            conn.commit()
            self.assertTrue(conn.execute('SELECT 1 FROM "file" WHERE device IS NULL LIMIT 1').fetchone())
            with self.assertRaises(report_build.ReportNotFresh) as ctx:
                report_build.build_report(conn, _report_config(world), world["base"], now=lambda: NOW)
            self.assertIs(ctx.exception.note_old_report, True)
            self.assertIn("catalogs were scanned after the files", str(ctx.exception))
            self.assertNotIn("must not be acted on", str(ctx.exception))
            self.assertNotIn("device numbers", str(ctx.exception))

        with self.subTest("mixed inventory runs"):
            sub = os.path.join(self.top, "mixed_inv")
            world = _make_world(sub, include_second_lib=True)
            conn = _populate_db(world)
            self.addCleanup(conn.close)
            lib2 = world["config"]["library_roots"][1]
            self.assertNotEqual(paths.norm(world["lib"]), paths.norm(lib2))
            scan_id = store.begin_scan(conn, world["lib"], "files", now=lambda: NOW)
            store.finish_scan(conn, scan_id, "complete", now=lambda: NOW)
            with self.assertRaises(report_build.ReportNotFresh) as ctx:
                report_build.build_report(conn, _report_config(world), world["base"], now=lambda: NOW)
            self.assertIs(ctx.exception.note_old_report, True)
            self.assertIn("was last scanned by an earlier inventory run", str(ctx.exception))
            self.assertIn(lib2, str(ctx.exception))

        with self.subTest("unmatched live_catalog"):
            sub = os.path.join(self.top, "bad_live")
            world = _make_world(sub)
            conn = _populate_db(world)
            self.addCleanup(conn.close)
            missing_live = os.path.join(world["cats"], "missing-live.lrcat")
            bad_cfg = dataclasses.replace(_report_config(world), live_catalog=missing_live)
            with self.assertRaises(report_build.ReportNotFresh) as ctx:
                report_build.build_report(conn, bad_cfg, world["base"], now=lambda: NOW)
            self.assertIs(ctx.exception.note_old_report, True)
            self.assertIn("live_catalog", str(ctx.exception))
            self.assertIn(missing_live, str(ctx.exception))

        with self.subTest("unmatched old_states"):
            sub = os.path.join(self.top, "bad_old")
            world = _make_world(sub)
            conn = _populate_db(world)
            self.addCleanup(conn.close)
            missing_old = os.path.join(world["cats"], "missing-old.lrcat")
            bad_cfg = dataclasses.replace(_report_config(world), old_states=[missing_old])
            with self.assertRaises(report_build.ReportNotFresh) as ctx:
                report_build.build_report(conn, bad_cfg, world["base"], now=lambda: NOW)
            self.assertIs(ctx.exception.note_old_report, True)
            self.assertIn("old_states", str(ctx.exception))
            self.assertIn(missing_old, str(ctx.exception))

        with self.subTest("files scan without device numbers"):
            sub = os.path.join(self.top, "no_device")
            world = _make_world(sub)
            conn = _populate_db(world)
            self.addCleanup(conn.close)
            self.assertNotEqual(paths.norm(world["lib"]), paths.norm(world["backup"]))
            conn.execute(
                'UPDATE "file" SET device = NULL WHERE scan_id = ('
                'SELECT id FROM "scan" WHERE kind = ? AND root = ? ORDER BY id DESC LIMIT 1)',
                ("files", world["backup"]),
            )
            conn.commit()
            self.assertTrue(conn.execute('SELECT 1 FROM "file" WHERE device IS NULL LIMIT 1').fetchone())
            with self.assertRaises(report_build.ReportNotFresh) as ctx:
                report_build.build_report(conn, _report_config(world), world["base"], now=lambda: NOW)
            self.assertIs(ctx.exception.note_old_report, True)
            self.assertTrue(str(ctx.exception).startswith("run inventory again, then hash:"), str(ctx.exception))
            self.assertIn(world["backup"], str(ctx.exception))
            self.assertNotIn(world["lib"], str(ctx.exception))

    def test_build_report_plus_write_report_matches_cli_report_bytes(self):
        """GIVEN identical library state and fixed now timestamp,
        WHEN report.write_report writes build_report output vs cli.main report,
        THEN summary.md and all 11 CSV files are byte-identical."""
        world = _make_world(self.top)
        base = world["base"]
        world["config"]["catalog_roots"] = [self.top]
        with open(os.path.join(base, "work", "config.json"), "w", encoding="utf-8", newline="\n") as handle:
            json.dump(world["config"], handle)
        for cmd in ("catalogs", "inventory", "hash"):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = cli.main(
                    ["--base", base, cmd],
                    processes=lambda: ["explorer.exe"],
                    now=lambda: NOW,
                    attrs_of=lambda path, st: 0,
                )
            self.assertEqual(code, 0)

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(
                ["--base", base, "report"],
                processes=lambda: ["explorer.exe"],
                now=lambda: NOW,
                attrs_of=lambda path, st: 0,
            )
        self.assertEqual(code, 0)
        cli_out = os.path.join(base, "out")
        cli_bytes = _snapshot_dir(cli_out)

        out_direct = os.path.join(self.top, "out_direct")
        conn = store.connect(os.path.join(base, "work", "lrclean.sqlite"))
        self.addCleanup(conn.close)
        result = report_build.build_report(conn, _report_config(world), world["base"], now=lambda: NOW)
        self.assertEqual(result.coverage["limiting"], [])
        report.write_report(out_direct, result.sections, result.coverage, result.limits)
        direct_bytes = _snapshot_dir(out_direct)

        self.assertEqual(len(direct_bytes), 12)
        self.assertEqual(set(direct_bytes), set(cli_bytes))
        for name in sorted(cli_bytes):
            with self.subTest(file=name):
                self.assertEqual(direct_bytes[name], cli_bytes[name])

    def test_pilot_modules_have_no_cli_imports_and_are_discovered(self):
        """GIVEN lrclean/scan_state.py, lrclean/report_build.py, and pyproject.toml,
        WHEN inspected via AST and package discovery,
        THEN neither module imports any cli* module (nor report in report_build) and both are discovered under packages = ['lrclean']."""
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for mod_name in ("scan_state", "report_build"):
            path = os.path.join(repo_root, "lrclean", f"{mod_name}.py")
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read(), filename=path)
            imported: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    imported.append(mod)
                    for alias in node.names:
                        imported.append(f"{mod}.{alias.name}" if mod else alias.name)
            for name in imported:
                parts = name.split(".")
                self.assertFalse(
                    any(part.startswith("cli") for part in parts),
                    f"{mod_name}.py unexpectedly imports cli module: {name}",
                )
            if mod_name == "report_build":
                self.assertNotIn("lrclean.report", imported)
                self.assertNotIn("report", imported)

        with open(os.path.join(repo_root, "pyproject.toml"), "rb") as handle:
            packages = tomllib.load(handle)["tool"]["setuptools"]["packages"]
        self.assertEqual(packages, ["lrclean"])

        lrclean_pkg = importlib.import_module("lrclean")
        discovered = {m.name for m in pkgutil.iter_modules(lrclean_pkg.__path__) if not m.ispkg}
        self.assertTrue({"scan_state", "report_build"} <= discovered)
        importlib.import_module("lrclean.scan_state")
        importlib.import_module("lrclean.report_build")

        if importlib.util.find_spec("setuptools") is not None:
            import setuptools
            dist = setuptools.Distribution({"packages": packages, "script_name": "pyproject.toml"})
            cmd = dist.get_command_obj("build_py")
            cmd.ensure_finalized()
            pkg_mods = {m for _, m, _ in cmd.find_package_modules("lrclean", os.path.join(repo_root, "lrclean"))}
            self.assertTrue({"scan_state", "report_build"} <= pkg_mods)


if __name__ == "__main__":
    unittest.main()

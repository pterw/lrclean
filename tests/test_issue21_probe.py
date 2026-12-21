"""Probe that Phase A runs from a long tool folder when Windows long paths are off (#21)."""

import contextlib
import ctypes
import io
import json
import os
import shutil
import tempfile
import unittest

import synth
from lrclean import cli, paths

LENGTHS = (200, 228, 232, 245)
STEPS = ("catalogs", "inventory", "hash", "report")


def tool_folder(top: str, length: int) -> str:
    """Create and return a folder under `top` whose full path is exactly `length` characters."""
    path = top
    while length - len(path) - 1 > 51:
        path = os.path.join(path, "d" * 50)
    remaining = length - len(path) - 1
    if remaining < 1:
        raise ValueError(f"cannot build a {length}-character folder under {top!r}")
    path = os.path.join(path, "d" * remaining)
    os.makedirs(paths.fs_path(path))
    return path


def long_paths_enabled() -> int:
    """Return this process's long-path flag from `ntdll.RtlAreLongPathsEnabled`."""
    ntdll = ctypes.WinDLL("ntdll")
    ntdll.RtlAreLongPathsEnabled.restype = ctypes.c_ubyte
    return int(ntdll.RtlAreLongPathsEnabled())


def remove_tree(path: str) -> None:
    """Remove the tree at `path`, prefixing it so files past the Windows path limit are reachable."""
    if os.name == "nt" and not path.startswith("\\\\?\\"):
        path = "\\\\?\\" + os.path.abspath(path)
    shutil.rmtree(path)


class LongToolFolderProbe(unittest.TestCase):
    def run_steps(self, top: str, length: int) -> tuple[list[tuple[str, int, str]], tuple[str, int] | None]:
        """Write a one-photo library, one catalog and `work/config.json` under a tool folder of `length`
        characters, run the four Phase A steps in order, and return `(results, failed)`: each result is
        `(step, exit_code, message)`, and `failed` is the first `(step, exit_code)` or None."""
        lib = os.path.join(top, "lib")
        cats = os.path.join(top, "cats")
        base = tool_folder(top, length)
        synth.make_tree(lib, {"shoot-a/IMG_0001.ARW": b"a" * 100})
        os.makedirs(cats)
        catalog = os.path.join(cats, "shoot-a.lrcat")
        synth.make_catalog(catalog, [{"root": lib.replace("\\", "/") + "/",
                                      "folder": "shoot-a/", "base": "IMG_0001"}])
        config = {
            "library_roots": [lib], "backup_roots": [], "catalog_roots": [cats],
            "photo_root": lib, "group_depth": 1, "exclude": [], "live_catalog": None,
            "old_states": [], "excluded_catalogs": [],
        }
        os.makedirs(paths.fs_path(os.path.join(base, "work")))
        with open(paths.fs_path(os.path.join(base, "work", "config.json")), "w",
                  encoding="utf-8", newline="\n") as handle:
            json.dump(config, handle)
        results = []
        failed = None
        for step in STEPS:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["--base", base, step], processes=lambda: ["explorer.exe"])
            message = (err.getvalue().strip() or out.getvalue().strip()).replace("\r", "").replace("\n", " | ")
            results.append((step, code, message))
            if code != 0:
                failed = (step, code)
                break
        return results, failed

    def test_issue21_phase_a_runs_from_a_long_tool_folder(self):
        """GIVEN a one-photo library and a tool folder of each probe length,
        WHEN catalogs, inventory, hash and report run with long paths off in this process,
        THEN the process reports long paths off and no length fails (#21)."""
        enabled = long_paths_enabled()
        print(f"long paths enabled in this process: {enabled}")
        failed = {}
        for length in LENGTHS:
            top = tempfile.mkdtemp()
            self.addCleanup(remove_tree, top)
            results, first_failure = self.run_steps(top, length)
            line = "; ".join(f"{step}={code}" + (f" ({message})" if message else "")
                             for step, code, message in results)
            print(f"{length}: {line}")
            if first_failure is not None:
                failed[length] = first_failure
        self.assertEqual(enabled, 0)
        self.assertEqual(failed, {})


if __name__ == "__main__":
    unittest.main()

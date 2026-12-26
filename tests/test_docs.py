"""The tables of the guide and of the design name what the code has: a name added to one alone fails here."""

import dataclasses
import re
import unittest
from pathlib import Path

from lrclean import cli, cli_mover, config, copies, rejects, report

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs" / "guide.md"
DESIGN = ROOT / "docs" / "process" / "specs" / "2026-11-11-lr-cleanup-design.md"


def _section(text: str, heading: str) -> str:
    """The text between `heading` and the next heading of any level."""
    body = text.split(f"\n{heading}\n", 1)[1]  # a renamed heading is an IndexError, never an empty table
    return re.split(r"\n#+ ", body, maxsplit=1)[0]


def _names(text: str, heading: str, column: int = 0) -> list[str]:
    """The first word of each backticked text in `column` of the table rows under `heading`."""
    rows = (line for line in _section(text, heading).splitlines() if line.startswith("|"))
    cells = (row.strip("|").split("|")[column] for row in rows)
    return [found.split()[0] for cell in cells for found in re.findall(r"`([^`]+)`", cell)]


class DocumentTests(unittest.TestCase):
    def test_each_table_names_exactly_what_the_code_has(self):
        """GIVEN a table of the guide or the design and the code it describes,
        WHEN the names of both are compared,
        THEN they are the same, so that a user finds each name the tool prints and a builder finds each module."""
        guide, design = GUIDE.read_text(encoding="utf-8"), DESIGN.read_text(encoding="utf-8")
        # its sentence depends on what the run saw (cli_mover._show_stopped_stage), so _REASONS does not hold it
        reasons = [*cli_mover._REASONS, "rollback_failed"]
        # summary.md is written beside the sections and is not one of them
        files = [*(section.filename for section in report.SECTIONS.values()), "summary.md"]
        modules = [f"lrclean/{path.name}" for path in (ROOT / "lrclean").glob("*.py")]
        for text, heading, column, names in (
            (guide, "## Commands", 1, cli._COMMANDS),
            (guide, "## Configuration: `work/config.json`", 0, [f.name for f in dataclasses.fields(config.Config)]),
            (guide, "## Reject check verdicts", 0, rejects.VERDICTS),
            (guide, "## Held and refused rows", 0, reasons),
            (guide, "## Copies that stay", 0, copies.REASONS),
            (guide, "## Report files", 0, files),
            (design, "### Modules", 0, modules),
        ):
            with self.subTest(heading):
                self.assertEqual(sorted(_names(text, heading, column)), sorted(names))

    def test_the_design_still_holds_its_configuration_and_its_schema(self):
        """GIVEN phase A of the design, whose configuration and schema stand in no table,
        WHEN its headings and both sections are read,
        THEN each stands once, in order and with its main names, because other tasks build on them."""
        phase = DESIGN.read_text(encoding="utf-8").split("\n## Phase A: the report tool\n", 1)[1].split("\n## ", 1)[0]
        held = {"### Run configuration": ("`work/config.json`", "`photo_root`"),
                "### Frozen schema": ("`scan(", "`record(", "`file(")}
        order = [*held, "### Rules the code must hold"]
        self.assertEqual([line for line in phase.splitlines() if line in order], order)
        for heading, names in held.items():
            for name in names:
                with self.subTest(heading, name=name):
                    self.assertIn(name, _section(phase, heading))


if __name__ == "__main__":
    unittest.main()

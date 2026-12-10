"""Check that removal-list writers and readers agree on the proof."""

import hashlib
import tempfile
import unittest
from pathlib import Path

from lrclean import copy_out, list_proof, reject_out
from test_copy_out import built, copy
from test_reject_out import reject


class ListProofTest(unittest.TestCase):
    def test_both_writers_preserve_scan_facts_and_prove_the_written_list(self):
        """GIVEN reject and copy results with distinct scan facts or no scans
        WHEN both writers summarize the removal lists and the reader parses them
        THEN the proof reports the scan identities and hashes the actual list bytes (rule 34)."""
        scans = [
            {"kind": "catalogs", "id": 7, "root": "C:/shoot-a", "status": "complete", "finished": "t1"},
            {"kind": "files", "id": 12, "root": "C:/shoot-b", "status": "partial", "finished": "t2"},
        ]
        cases = [
            (scans, {("catalogs", 7), ("files", 12)}, [
                "- catalogs scan 7 of C:/shoot-a: complete, finished t1",
                "- files scan 12 of C:/shoot-b: partial, finished t2",
            ]),
            ([], set(), ["- none"]),
        ]
        for writer, rows in ((reject_out.write_outputs, [reject()]),
                             (copy_out.write_outputs, built([copy()]))):
            for scan_rows, expected_scans, expected_lines in cases:
                with self.subTest(writer=writer.__module__, scans=bool(scan_rows)):
                    with tempfile.TemporaryDirectory() as out:
                        summary = reject_out.SummaryInput("t3", scan_rows, [], [])
                        *_, list_path, summary_path = writer(out, rows, roots=2, summary=summary)
                        text = Path(summary_path).read_bytes().decode("utf-8")
                        digest = hashlib.sha256(Path(list_path).read_bytes()).hexdigest()
                    lines = text.split("\n")
                    start = lines.index("## Scans")
                    self.assertEqual(lines[start + 1:start + 3 + len(expected_lines)],
                                     ["", *expected_lines, ""])
                    self.assertTrue(text.endswith(f"\n## Removal list\n\n- SHA-256: {digest}\n"))
                    self.assertEqual(list_proof.parse(text), (expected_scans, digest))

    def test_rule34_parse_requires_an_exact_final_proof_line_without_trailing_text(self):
        """GIVEN a summary whose final proof line has an exact digest or the same digest with a same-line suffix
        WHEN list_proof.parse reads the summary
        THEN the exact proof returns the digest while trailing text on that line returns None (rule 34)."""
        digest = hashlib.sha256(b"removal-list").hexdigest()
        self.assertEqual(len(digest), 64)
        header = "# Summary\n\n## Scans\n\n- catalogs scan 7 of C:/shoot-a: complete, finished t1\n\n## Removal list\n\n"
        for suffix, expected in (("", digest), (" trailing", None)):
            with self.subTest(suffix=suffix):
                text = f"{header}- SHA-256: {digest}{suffix}\n"
                self.assertEqual(list_proof.parse(text), ({("catalogs", 7)}, expected))

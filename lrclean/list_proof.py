"""Render and parse the removal-list summary proof used by rule 34."""

import re

_SCAN_LINE = re.compile(r"^- (\w+) scan (\d+) of ", re.MULTILINE)
_LIST_HEADING = "## Removal list"
_DIGEST_PREFIX = "- SHA-256: "
_LIST_LINE = re.compile(rf"^{_LIST_HEADING}\r?\n\r?\n{_DIGEST_PREFIX}([0-9a-f]{{64}})\r?$", re.MULTILINE)


def scan_lines(scans: list[dict]) -> list[str]:
    """Render the scans section of a removal-list summary."""
    lines = [f"- {s['kind']} scan {s['id']} of {s['root']}: {s['status']}, finished {s['finished']}"
             for s in scans] or ["- none"]
    return ["## Scans", "", *lines]


def removal_lines(digest: str) -> list[str]:
    """Render the removal-list section with the SHA-256 of the written list."""
    return [_LIST_HEADING, "", f"{_DIGEST_PREFIX}{digest}"]


def parse(text: str | None) -> tuple[set[tuple[str, int]] | None, str | None]:
    """Return the named scan facts and first matching digest, or None for absent facts."""
    if text is None:
        return None, None
    scans = {(kind, int(number)) for kind, number in _SCAN_LINE.findall(text)}
    listed = _LIST_LINE.search(text)
    return scans, listed.group(1) if listed else None

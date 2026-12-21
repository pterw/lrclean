"""Read and check `work/config.json`."""

import json
import ntpath

from lrclean import backup_plan

LIST_KEYS = ("library_roots", "backup_roots", "catalog_roots", "exclude", "old_states",
             "excluded_catalogs", "archive_roots")
KEYS = ("library_roots", "backup_roots", "catalog_roots", "photo_root", "group_depth",
        "exclude", "live_catalog", "old_states", "excluded_catalogs")


class ConfigError(Exception):
    def __init__(self, key: str, detail: str = ""):
        super().__init__(key, detail)
        self.key, self.detail = key, detail

    def __str__(self) -> str:
        return f"{self.key}: {self.detail}" if self.detail else self.key


def _valid(key: str, value) -> bool:
    """Return True if configuration `value` satisfies the expected type and bounds for `key`."""
    if key in LIST_KEYS:
        return isinstance(value, list) and all(isinstance(item, str) for item in value)
    if key == "group_depth":
        return type(value) is int and value >= 1
    if key == "live_catalog":
        return value is None or isinstance(value, str)
    return isinstance(value, str)


def load_config(path: str) -> dict:
    """Load, type-check, and path-validate `config.json` at `path`, returning the configuration dict."""
    try:
        with open(path, encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        raise ConfigError(path, f"cannot read the configuration file ({exc})") from exc
    if not isinstance(data, dict):
        raise ConfigError(path, "the configuration file is not a JSON object")
    for key in KEYS:
        if key not in data or not _valid(key, data[key]):
            raise ConfigError(key, "missing or of the wrong type")
    if "archive_roots" in data and not _valid("archive_roots", data["archive_roots"]):
        raise ConfigError("archive_roots", "must be a list of strings")
    for key in (*LIST_KEYS, "photo_root", "live_catalog"):
        for item in _path_items(data.get(key)):
            _check_spelling(key, item)
    _check_overlaps(data)
    return data


def _path_items(value) -> list[str]:
    """Normalize a configuration path value (list, string, or None) into a list of path strings."""
    if isinstance(value, list):
        return value
    return [] if value is None else [value]


def _check_spelling(key: str, item: str) -> None:
    """Validate one configuration path `item` for control chars, absoluteness, and clean segments; return None."""
    if any(ord(char) < 32 for char in item):
        raise ConfigError(key, f"{item!r} holds a control character; write each backslash twice "
                               "or use forward slashes")
    if not ntpath.isabs(item):
        raise ConfigError(key, f"{item!r} is not an absolute path")
    if item.startswith("\\\\?\\") and "/" in item:
        raise ConfigError(key, f"{item!r} holds a forward slash in an extended path")
    spelling = item.replace("\\", "/")
    if "//" in spelling[1:]:  # allow the leading pair in UNC and extended paths
        raise ConfigError(key, f"{item!r} holds an empty path segment")
    if {".", ".."} & set(spelling.split("/")):
        raise ConfigError(key, f"{item!r} holds a '.' or '..' segment")


def _overlap(first: str, second: str) -> bool:
    """Return True when either path is inside or equal to the other."""
    return backup_plan.is_inside(first, second) or backup_plan.is_inside(second, first)


def _check_overlaps(cfg: dict) -> None:
    """Refuse overlapping roots within a category or between `library_roots` and `backup_roots`; return None."""
    for key in ("library_roots", "backup_roots", "catalog_roots"):
        roots = cfg[key]
        for number, first in enumerate(roots):
            for second in roots[number + 1:]:
                if _overlap(first, second):
                    raise ConfigError(key, f"{first!r} and {second!r} are the same folder or one holds the "
                                           "other; keep only one of them (the outer one)")
    for library in cfg["library_roots"]:
        for backup in cfg["backup_roots"]:
            if _overlap(library, backup):
                raise ConfigError("backup_roots", f"library_roots entry {library!r} and backup_roots entry "
                                                  f"{backup!r} are the same folder or one holds the other; "
                                                  "keep the library and its backup in separate folders")

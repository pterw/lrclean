"""Shared path helpers: normalisation, long-path access, file kinds."""

import ntpath
import os
import re
import unicodedata

RAW_EXTS = frozenset("arw cr2 cr3 dng nef nrw orf pef raf rw2 srw".split())
JPEG_EXTS = frozenset({"jpg", "jpeg"})
PHOTO_EXTS = RAW_EXTS | JPEG_EXTS
SIDECAR_EXTS = frozenset({"xmp", "acr"})
PLACEHOLDER_MASK = 0x1000 | 0x40000 | 0x400000
LONG_LIMIT = 247
NAME_LIMIT = 255

_EXT_PREFIX = "\\\\?\\"
_EXT_UNC_PREFIX = "\\\\?\\UNC\\"
_SEPARATORS = re.compile(r"[\\/]")
_ESCAPED_PREFIX = _EXT_PREFIX.replace("\\", "\\\\")
_ESCAPED_UNC_PREFIX = _EXT_UNC_PREFIX.replace("\\", "\\\\")


def strip_prefix(path: str) -> str:
    """Strip Windows `\\\\?\\` or `\\\\?\\UNC\\` extended-length prefix from `path` and return it."""
    if path.startswith(_EXT_UNC_PREFIX):
        return "\\\\" + path[len(_EXT_UNC_PREFIX):]
    if path.startswith(_EXT_PREFIX):
        return path[len(_EXT_PREFIX):]
    return path


def error_text(exc: Exception) -> str:
    """Return `str(exc)` for any exception, with the escaped form of an extended path prefix removed and nothing
    else changed."""
    text = str(exc)
    return text.replace(_ESCAPED_UNC_PREFIX, "\\\\\\\\").replace(_ESCAPED_PREFIX, "")


def norm(path: str) -> str:
    """Return normalized NFC lowercase forward-slash path for `path` (empty string if empty)."""
    if not path:
        return ""
    text = strip_prefix(path).replace("\\", "/")
    text = unicodedata.normalize("NFC", text).lower()
    text = unicodedata.normalize("NFC", text)
    is_drive_root = len(text) == 3 and text[1] == ":" and text[2] == "/"
    if not is_drive_root:
        text = text.rstrip("/") or "/"
    return text


def is_inside(path: str, root: str, *, below_only: bool = False) -> bool:
    """Return True if `path` is inside `root` (or strictly below when `below_only` is True)."""
    inner, outer = norm(os.path.normpath(path)), norm(os.path.normpath(root))
    if inner == outer:
        return not below_only
    return inner.startswith(outer.rstrip("/") + "/")


def bad_part(path: str) -> str:
    """Name a dot/space-ending component that requires an exact Windows spelling, or return "".

    Windows drops a dot or a space at the end of a folder or file name, so `D:\\Photos.` opens `D:\\Photos`. The parts
    `.` and `..` do not count: Windows resolves them, it does not rename them.
    """
    for part in _SEPARATORS.split(path):
        if part not in (".", "..") and part.endswith((".", " ")):
            return f"the name {part!r} ends in a dot or a space"
    return ""


def bad_file_parts(tail: str) -> bool:
    """Return True if a component of `tail` is `.` or `..`, or holds a character that no Windows file name may hold."""
    return any(part in (".", "..") for part in _SEPARATORS.split(tail)) or bool(re.search(r'[:*?"<>|\x00-\x1f]', tail))


def file_key(path: str) -> str:
    """Return the key by which two absolute Windows file paths are compared, or "" for a path that names no exact file.

    A drive or UNC path, its extended form included, keeps every name as written, with a dot or a space at its end.
    A relative path, a stream, a device path and a path with a `.` or `..` part have no key.
    """
    plain = strip_prefix(path)
    drive, root, tail = ntpath.splitroot(plain.replace("/", "\\"))
    if not root or not (re.fullmatch(r"[a-zA-Z]:", drive) or drive.startswith("\\\\")):
        return ""
    if drive.startswith(("\\\\?\\", "\\\\.\\")) or ":" in drive[2:]:
        return ""
    if path.startswith(_EXT_PREFIX) and ("/" in path or "\\\\" in path[len(_EXT_PREFIX):]):
        return ""
    if bad_file_parts(tail):
        return ""
    # normcase also folds letters beyond U+FFFF, which NTFS keeps apart.
    return re.sub("[\0-\uffff]+", lambda part: ntpath.normcase(part[0]), ntpath.normpath(plain))


def fs_path(path: str) -> str:
    """The spelling to hand to Windows for `path`: with the extended prefix where an ordinary path fails.

    Use the extended form for long paths, literal dot/space endings and DOS device-like names. The prefix prevents a
    name from being shortened or interpreted as a device. Add it after `ntpath.normpath`, because a prefixed path is
    not cleaned up: a `/`, a doubled separator or a `.` part would make it fail. `ntpath.isreserved` is also true for
    a part that holds a `:`, a wildcard or a control character. Every other path, a relative path and a bare `C:` come
    back unchanged.
    """
    if path.startswith(_EXT_PREFIX) or (
        name_units(path) <= LONG_LIMIT and not bad_part(path) and not ntpath.isreserved(path)
    ):
        return path
    clean = ntpath.normpath(path)
    if clean.startswith(("\\\\?\\", "\\\\.\\")):  # spelled `//?/` or a device path: already Windows' own form
        return clean
    if clean.startswith("\\\\"):
        return _EXT_UNC_PREFIX + clean[2:]
    return _EXT_PREFIX + clean if clean[1:3] == ":\\" and clean[0].isalpha() else path


def file_type(name: str) -> str:
    """Return the extension in lower case without the dot, or "".

    Dots and spaces at the end of the name do not count, because they are no part of the type, and the file keeps
    its full name everywhere else. A name that is only dots, or whose last part starts with a dot, has no type.
    """
    return ntpath.splitext(name.rstrip(". "))[1][1:].casefold()


def base_name(name: str) -> str:
    """Return the name without its extension; dots and spaces at its end do not count, as for `file_type`."""
    return ntpath.splitext(name.rstrip(". "))[0]


def name_units(name: str) -> int:
    """Measure a Windows name component in UTF-16 code units."""
    return len(name.encode("utf-16-le", errors="surrogatepass")) // 2


def signed64(n: int) -> int:
    """Convert unsigned 64-bit integer `n` to signed two's-complement 64-bit `int` and return it."""
    return n if n < 2**63 else n - 2**64


def is_placeholder(attrs: int) -> bool:
    """Return True if Windows file attributes `attrs` indicate an online-only placeholder."""
    return bool(attrs & PLACEHOLDER_MASK)


def volume(path: str) -> str:
    """Return lowercase drive letter prefix (e.g. 'c:') for `path`, or '' if none."""
    text = strip_prefix(path)
    if len(text) >= 2 and text[1] == ":" and text[0].isalpha():
        return text[:2].lower()
    return ""


def split_path(path: str) -> tuple[str, str]:
    """Split `path` on the last '/' or '\\\\', returning `(folder, name)`."""
    cut = max(path.rfind("/"), path.rfind("\\"))
    if cut < 0:
        return "", path
    return path[:cut], path[cut + 1:]


def make_container(kind: str, folder_norm: str) -> str:
    """Format and return container tag `'<kind>:<folder_norm>'`."""
    return f"{kind}:{folder_norm}"


def split_container(value: str) -> tuple[str, str] | None:
    """Split container tag `value` into `(kind, folder)`, or return None if empty."""
    if not value:
        return None
    kind, _, folder = value.partition(":")
    return kind, folder

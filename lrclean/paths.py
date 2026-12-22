"""Shared path helpers: normalisation, long-path access, file kinds."""

import os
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


def _strip_prefix(path: str) -> str:
    """Strip Windows `\\\\?\\` or `\\\\?\\UNC\\` extended-length prefix from `path` and return it."""
    if path.startswith(_EXT_UNC_PREFIX):
        return "\\\\" + path[len(_EXT_UNC_PREFIX):]
    if path.startswith(_EXT_PREFIX):
        return path[len(_EXT_PREFIX):]
    return path


def norm(path: str) -> str:
    """Return normalized NFC lowercase forward-slash path for `path` (empty string if empty)."""
    if not path:
        return ""
    text = _strip_prefix(path).replace("\\", "/")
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


def fs_path(path: str) -> str:
    """Return Windows extended-length path when `path` exceeds `LONG_LIMIT`, otherwise `path` unchanged."""
    if len(path) <= LONG_LIMIT or path.startswith(_EXT_PREFIX):
        return path
    if path.startswith(("\\\\", "//")):
        return _EXT_UNC_PREFIX + path[2:].replace("/", "\\")
    if len(path) >= 2 and path[1] == ":" and path[0].isalpha():
        return _EXT_PREFIX + path.replace("/", "\\")
    return path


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
    text = _strip_prefix(path)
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

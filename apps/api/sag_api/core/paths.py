"""Storage names and Windows filesystem paths. Keep I/O prefixes out of records and URLs."""

from __future__ import annotations

import os
import re
from base64 import b32encode
from pathlib import Path
from urllib.parse import quote


def storage_id(value: str) -> str:
    """Represent a UUID in 26 lowercase Base32 characters without dropping any bits.

    The database, URLs and interchange formats use the original ID. Named,
    non-UUID identifiers keep their spelling. Callers still validate ownership.
    """
    if not re.fullmatch(r"[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value, re.I):
        return value
    raw = bytes.fromhex(value.replace("-", ""))
    return b32encode(raw).decode("ascii").rstrip("=").lower()


def long_path(path: str | Path) -> Path:
    """Use the extended path namespace for filesystem calls, including UNC shares."""
    if os.name != "nt":
        return Path(path)
    absolute = os.path.abspath(path)
    if absolute.startswith("\\\\?\\"):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def resolved_path(path: str | Path) -> Path:
    """Resolve even a long path and return the ordinary spelling for comparisons."""
    resolved = long_path(path).resolve()
    if os.name != "nt":
        return resolved
    value = str(resolved)
    if value.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + value[8:])
    return Path(value.removeprefix("\\\\?\\"))


def sqlite_file_uri(path: Path) -> str:
    """Encode a local SQLite filename separately from its read-only URI options."""
    resolved = long_path(path).resolve()
    if os.name == "nt":
        # Path.as_uri treats the extended prefix as an authority. SQLite needs
        # the entire native path, including its question mark, in the filename.
        return "file:" + quote(str(resolved), safe="")
    return resolved.as_uri()

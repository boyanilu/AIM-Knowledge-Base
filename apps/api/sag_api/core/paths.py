"""Storage names and Windows filesystem paths. Keep I/O prefixes out of records and URLs."""

from __future__ import annotations

import os
import re
import stat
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


def source_directory_names(source_id: str) -> tuple[str, ...]:
    """The current source directory and, for UUIDs, its pre-Base32 name."""
    current = storage_id(source_id)
    return (current,) if current == source_id else (current, source_id)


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


def _ordinary_path(path: Path) -> Path:
    if os.name != "nt":
        return path
    value = str(path)
    if value.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + value[8:])
    return Path(value.removeprefix("\\\\?\\"))


def absolute_path(path: str | Path) -> Path:
    """Normalize configured storage paths without following links or persisting I/O prefixes."""
    return _ordinary_path(Path(os.path.abspath(path)))


def resolved_path(path: str | Path) -> Path:
    """Resolve even a long path and return the ordinary spelling for comparisons."""
    return _ordinary_path(long_path(path).resolve())


def source_location(upload_dir: str | Path, source_id: str, recorded: str | Path) -> tuple[Path, Path]:
    """Bind a recorded path to its exact source directory, including pre-Base32 libraries.

    The configured root may be a mount. Only that prefix may be replaced. Never
    search a second directory for a missing file or resolve a descendant link.
    """
    configured = absolute_path(upload_dir)
    root = resolved_path(upload_dir)
    reference = _ordinary_path(Path(recorded)).absolute()
    prefixes = {configured, root}
    if ".." in reference.parts:
        # Older installations stored the upload root relative to the API cwd,
        # e.g. ../data/uploads. Accept that spelling only up to the root.
        cwd = Path.cwd()
        for base in (configured, root):
            if base.anchor.casefold() == cwd.anchor.casefold():
                prefixes.add(cwd / os.path.relpath(base, cwd))
    for prefix in prefixes:
        if not reference.is_relative_to(prefix):
            continue
        relative = reference.relative_to(prefix)
        if not relative.parts or ".." in relative.parts:
            continue
        if relative.parts[0] in source_directory_names(source_id):
            return root / relative.parts[0], root / relative
    raise ValueError("文档文件不在当前信源目录内")


def checked_image_stat(path: Path) -> os.stat_result:
    """Revalidate an already confined absolute path before opening the file."""
    io_path = long_path(path)
    try:
        if not path.is_absolute() or ".." in path.parts or io_path.resolve() != io_path:
            raise OSError("图片路径已重定向")
    except RuntimeError as exc:
        raise OSError("图片路径存在循环链接") from exc
    info = io_path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("图片不是独立的普通文件")
    return info


def sqlite_file_uri(path: Path) -> str:
    """Encode a local SQLite filename separately from its read-only URI options."""
    resolved = long_path(path).resolve()
    if os.name == "nt":
        # Path.as_uri treats the extended prefix as an authority. SQLite needs
        # the entire native path, including its question mark, in the filename.
        return "file:" + quote(str(resolved), safe="")
    return resolved.as_uri()

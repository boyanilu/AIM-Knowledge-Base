"""Strict, Windows-safe filesystem cleanup helpers for document and source deletion."""

from __future__ import annotations

import os
import re
import shutil
import stat
import time
from pathlib import Path

from sag_api.core.paths import long_path, source_directory_names, storage_id
from sag_api.parsing.document_paths import is_storage_id
from sag_api.parsing.service import parsed_sidecar_paths

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+-]*$")


class DeletionCleanupError(OSError):
    """Filesystem cleanup still failed after retries; the delete job should retry later."""

    retryable = True


def _is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _make_writable(path: str | Path) -> None:
    # A staged .octx can be a hard link to an immutable published release.
    # Changing its mode would also make the retained copy writable.
    info = os.lstat(path)
    if _is_reparse_or_symlink(Path(path)) or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1):
        raise PermissionError("refusing to change permissions on a linked file")
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)


def _unlink_windows_readonly_link(path: str) -> None:
    """Unlink one name without clearing the read-only bit shared by all hard links."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel.SetFileInformationByHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    # DELETE, share read/write/delete, OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT.
    handle = kernel.CreateFileW(path, 0x10000, 7, None, 3, 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # FileDispositionInfoEx with DELETE | POSIX_SEMANTICS | IGNORE_READONLY_ATTRIBUTE.
        flags = wintypes.DWORD(0x01 | 0x02 | 0x10)
        if not kernel.SetFileInformationByHandle(handle, 21, ctypes.byref(flags), ctypes.sizeof(flags)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(handle)


def _clear_readonly(func, path: str, exc_info) -> None:
    if os.name == "nt" and func is os.unlink and getattr(exc_info[1], "winerror", None) == 5:
        info = os.lstat(path)
        if (
            stat.S_ISREG(info.st_mode) and info.st_nlink > 1
            and info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
            and not _is_reparse_or_symlink(Path(path))
        ):
            _unlink_windows_readonly_link(path)
            return
    try:
        _make_writable(path)
    except OSError:
        pass
    func(path)


def remove_path_strict(path: str | Path, *, retries: int = 3, delay: float = 0.05) -> bool:
    """Remove a file or directory strictly without following symlinks/junctions.

    Returns True when an existing entry was removed, False when already absent.
    Raises DeletionCleanupError (a retryable OSError) if removal still fails after
    retries, so delete jobs stay resumable.
    """
    target = long_path(path)
    if not os.path.lexists(target):
        return False

    last_error: OSError | None = None
    for attempt in range(max(1, retries)):
        try:
            if not os.path.lexists(target):
                return False
            if _is_reparse_or_symlink(target):
                if target.is_dir():
                    try:
                        os.rmdir(target)
                    except OSError:
                        os.unlink(target)
                else:
                    os.unlink(target)
            elif target.is_dir():
                shutil.rmtree(target, onerror=_clear_readonly)
            else:
                try:
                    os.unlink(target)
                except PermissionError:
                    _make_writable(target)
                    os.unlink(target)
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            last_error = exc
            if attempt + 1 < max(1, retries):
                time.sleep(delay * (attempt + 1))
    assert last_error is not None
    raise DeletionCleanupError(f"failed to remove {target}: {last_error}") from last_error


def remove_parsed_sidecars_strict(path: str) -> None:
    """Strictly remove an original document file and its parser sidecars."""
    for candidate in [path, *parsed_sidecar_paths(path)]:
        remove_path_strict(candidate)


def remove_document_upload_prefix_files(upload_dir: str, source_id: str, document_id: str) -> None:
    """Remove the document directory and its orphaned legacy prefixed files."""
    remove_documents_upload_prefix_files(upload_dir, source_id, [document_id])


def remove_documents_upload_prefix_files(upload_dir: str, source_id: str, document_ids: list[str]) -> None:
    """Scan each owned source directory once, even when retiring an entire partition."""
    prefixes = tuple(f"{value}_" for value in document_ids if _SAFE_ID.fullmatch(value))
    if not _SAFE_ID.fullmatch(source_id) or not prefixes:
        return
    owned = {name for value in document_ids if is_storage_id(name := storage_id(value))}
    # Legacy bundle imports stored parser output in <source UUID>/<document UUID>.
    legacy_ids = {value for value in document_ids if storage_id(value) != value}
    upload_root = long_path(upload_dir).resolve()
    for name in source_directory_names(source_id):
        _remove_document_files(upload_root, name, prefixes, owned, legacy_ids if name == source_id else set())


def _remove_document_files(
    upload_root: Path, name: str, prefixes: tuple[str, ...], owned: set[str], legacy_ids: set[str],
) -> None:
    source_dir = upload_root / name
    if not source_dir.exists() or _is_reparse_or_symlink(source_dir) or not source_dir.is_dir():
        return
    resolved_source = source_dir.resolve()
    if resolved_source.parent != upload_root:
        return

    for entry in sorted(resolved_source.iterdir(), key=lambda p: p.name):
        if entry.name not in owned and not entry.name.startswith(prefixes) and not (
            entry.name in legacy_ids and entry.is_dir()
        ):
            continue
        if _is_reparse_or_symlink(entry):
            continue
        remove_path_strict(entry)

    candidates_dir = resolved_source / ".document-candidates"
    if candidates_dir.is_dir() and not _is_reparse_or_symlink(candidates_dir):
        for doc_id in legacy_ids:
            remove_path_strict(candidates_dir / doc_id)
        try:
            candidates_dir.rmdir()
        except OSError:
            pass


def octx_document_workspace_dir(data_dir: str, document_id: str) -> Path | None:
    if not _SAFE_ID.fullmatch(document_id):
        return None
    return Path(data_dir) / "octx" / "document-workspaces" / document_id


def octx_source_workspace_dir(data_dir: str, source_id: str) -> Path | None:
    if not _SAFE_ID.fullmatch(source_id):
        return None
    return Path(data_dir) / "octx" / "workspaces" / source_id


def octx_transfer_staging_dir(data_dir: str, transfer_id: str) -> Path | None:
    if not _SAFE_ID.fullmatch(transfer_id):
        return None
    return Path(data_dir) / "octx" / "staging" / transfer_id

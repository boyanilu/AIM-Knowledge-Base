"""Strict, Windows-safe filesystem cleanup helpers for document and source deletion."""

from __future__ import annotations

import os
import re
import shutil
import stat
import time
from pathlib import Path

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


def _clear_readonly(func, path: str, _exc_info) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    func(path)


def remove_path_strict(path: str | Path, *, retries: int = 3, delay: float = 0.05) -> bool:
    """Remove a file or directory strictly without following symlinks/junctions.

    Returns True when an existing entry was removed, False when already absent.
    Raises DeletionCleanupError (a retryable OSError) if removal still fails after
    retries, so delete jobs stay resumable.
    """
    target = Path(path)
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
                    os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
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
    """Strictly remove an original document file and all of its `.parsed.*` sidecars."""
    for candidate in [path, *parsed_sidecar_paths(path)]:
        remove_path_strict(candidate)


def remove_document_upload_prefix_files(upload_dir: str, source_id: str, document_id: str) -> None:
    """Remove orphaned direct children matching `<document_id>_*` under `uploads/<source_id>/`."""
    if not _SAFE_ID.fullmatch(source_id) or not _SAFE_ID.fullmatch(document_id):
        return
    upload_root = Path(upload_dir).resolve()
    source_dir = upload_root / source_id
    if not source_dir.exists() or _is_reparse_or_symlink(source_dir) or not source_dir.is_dir():
        return
    resolved_source = source_dir.resolve()
    if resolved_source.parent != upload_root:
        return

    prefix = f"{document_id}_"
    for entry in sorted(resolved_source.iterdir(), key=lambda p: p.name):
        if not entry.name.startswith(prefix):
            continue
        if _is_reparse_or_symlink(entry):
            continue
        remove_path_strict(entry)

    candidates_dir = resolved_source / ".document-candidates"
    if candidates_dir.is_dir() and not _is_reparse_or_symlink(candidates_dir):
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

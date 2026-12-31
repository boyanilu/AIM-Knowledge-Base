"""Physical names inside an application-owned document or processing attempt."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import TYPE_CHECKING

from sag_api.core.paths import storage_id

if TYPE_CHECKING:
    from sag_api.db.models import Document
    from sag_api.schemas.document import DocumentOut


def is_parsed_only(document: Document | DocumentOut) -> bool:
    """OCTX installations and package snapshots without raw bytes own only Markdown."""
    if getattr(document, "octx_installation_id", None):
        return True
    if not getattr(document, "octx_document_id", None):
        return False
    # Managed originals always use original.<ext>. Older bundles used a UUID prefix.
    name = Path(document.storage_path or "").name
    return name == "snapshot.md" or (
        name == f"{document.id}_snapshot.md" and document.filename != "snapshot.md"
    )


def is_storage_id(name: str) -> bool:
    """A UUID uses 25 full Base32 symbols and three data bits in the last one."""
    return re.fullmatch(r"[a-z2-7]{25}[aeimquy4]", name) is not None


def is_publication_directory(directory: Path, source: Path, document_id: str) -> bool:
    """An attempt or restored version must belong to this specific document."""
    return directory.parent == source / ".document-candidates" / document_id or (
        directory.parent == source / storage_id(document_id)
        and (directory.name == "version" or is_storage_id(directory.name))
    )


def original_name(filename: str) -> str:
    """Keep the format for parser selection. The display name belongs to Document.filename."""
    _, dot, suffix = filename.lower().rpartition(".")
    return "original" + (dot + suffix if dot and re.fullmatch(r"[a-z0-9]{1,16}", suffix) else "")


def is_managed_original(path: Path) -> bool:
    # Do not claim caches next to arbitrary input files (including older uploads).
    return path.name == original_name(path.name) and is_storage_id(path.parent.name)


def parser_cache_path(path: str, signature: str) -> str:
    """Retain cache isolation across parser versions without repeating the upload name."""
    raw = Path(path)
    if is_managed_original(raw):
        key = hashlib.sha256(signature.encode()).hexdigest()[:16]
        return str(raw.with_name(f"parsed.{key}.md"))
    return f"{path}.parsed.{signature}.md"

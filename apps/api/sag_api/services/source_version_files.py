"""Files owned by one source version, independent of the live document tree.

The database publishes the completed directory. Only the owning operation may
remove its unpublished files. Reads never scan or reap another operation's work.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Callable, Collection, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path, PureWindowsPath
from typing import TypeVar

from sag_api.core.config import settings
from sag_api.core.errors import ValidationError
from sag_api.core.paths import long_path, resolved_path, source_location, storage_id
from sag_api.db.models import Document, Job
from sag_api.parsing.document_paths import is_managed_original, is_publication_directory
from sag_api.parsing.mineru_artifacts import (
    assets_dir_for,
    iter_asset_image_references,
    legacy_asset_name,
    markdown_image_paths,
)
from sag_api.services.deletion_cleanup import remove_path_strict

_Item = TypeVar("_Item")
_Result = TypeVar("_Result")
_WORKERS = 4


def _map_io(task: Callable[[_Item], _Result], items: Collection[_Item]) -> list[_Result]:
    """Keep input order, and join every open writer before failure cleanup."""
    if len(items) < _WORKERS:
        return list(map(task, items))
    with ThreadPoolExecutor(_WORKERS, thread_name_prefix="snapshot-files") as pool:
        return list(pool.map(task, items))


def _name(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value.endswith((".", " "))
        or any(char in value for char in "/\\:\x00")
        or PureWindowsPath(value).is_reserved()
    ):
        raise ValidationError("快照文件名无效")
    return value


def _id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", _name(value)):
        raise ValidationError("快照文件标识无效")
    return value


def _stat(path: Path) -> os.stat_result:
    info = long_path(path).lstat()
    if (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    ):
        raise ValidationError("快照不能包含链接或特殊文件")
    return info


def _under(root: Path, *names: str) -> Path:
    """Check every existing ancestor, including junctions to siblings on Windows."""
    for name in names:
        root = root / _name(name)
        try:
            _stat(root)
        except FileNotFoundError:
            pass
    return root


def source_upload_dir(source_id: str, *, upload_dir: str | None = None) -> Path:
    root = resolved_path(upload_dir if upload_dir is not None else settings.upload_dir)
    return _under(root, storage_id(_id(source_id)))


def snapshot_dir(source_id: str, snapshot_id: str) -> Path:
    source = source_upload_dir(source_id)
    current = _under(source, ".versions", storage_id(_id(snapshot_id)))
    # A sealed archive must keep both its directory names and its digest.
    if not long_path(current).exists() and (source.name != source_id or current.name != snapshot_id):
        legacy = _under(source.parent, source_id, ".versions", snapshot_id)
        if long_path(legacy).exists():
            return legacy
    return current


@contextmanager
def snapshot_graph(source_id: str, snapshot_id: str) -> Iterator[Path]:
    """The indexed lookup and the seal verification must cover the same link-free file."""
    path = _under(snapshot_dir(source_id, snapshot_id), "engine", "graph.sqlite3")
    before = _stat(path)
    yield path
    after = _stat(path)
    if (
        not os.path.samestat(before, after)
        or before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size
    ):
        raise ValidationError("读取期间快照索引已变化")


def _check_root(root: Path, source_id: str | None = None) -> None:
    if snapshot_dir(source_id or root.parent.parent.name, root.name) != root:
        raise ValidationError("快照目录与信源不匹配")


def _file(path: Path, destination: Path | None) -> tuple[int, str]:
    """Stream once, hashing the same bytes we write into a new, private file."""
    original = _stat(path)
    digest = hashlib.sha256()
    with long_path(path).open("rb") as src:
        if not os.path.samestat(original, os.fstat(src.fileno())):
            raise ValidationError("读取期间快照文件已被替换")
        with long_path(destination).open("xb") if destination else nullcontext() as dst:
            block_size = min(1024 * 1024, original.st_size + 1)
            while block := src.read(block_size):
                digest.update(block)
                if dst is not None:
                    dst.write(block)
            if dst is not None:
                dst.flush()
                os.fsync(dst.fileno())
        after = os.fstat(src.fileno())
        if original.st_size != after.st_size or original.st_mtime_ns != after.st_mtime_ns:
            raise ValidationError("读取期间快照文件内容已变化")
    return original.st_size, digest.hexdigest()


def _tree(root: Path, destination: Path | None = None, *, parallel_at: Path | None = None) -> tuple[int, str]:
    """Bind names, types and contents, irrespective of listing order or mtimes."""
    _stat(root)
    if destination:
        long_path(destination).mkdir(mode=0o700)
    with os.scandir(long_path(root)) as entries:
        children = sorted(entries, key=lambda item: item.name)

    def visit(entry: os.DirEntry) -> tuple[int, bytes]:
        name = _name(entry.name)
        path = root / name
        target = destination / name if destination else None
        directory = entry.is_dir(follow_symlinks=False)
        size, checksum = _tree(path, target, parallel_at=parallel_at) if directory else _file(path, target)
        return size, (b"D" if directory else b"F") + name.encode() + b"\0" + bytes.fromhex(checksum)

    # Only fan out at the document level. Sidecar trees never start nested pools.
    records = _map_io(visit, children) if root == parallel_at else map(visit, children)
    digest = hashlib.sha256()
    total = 0
    for size, descriptor in records:
        digest.update(descriptor)
        total += size
    return total, digest.hexdigest()


def seal(root: Path) -> tuple[int, str]:
    _check_root(root)
    return _tree(root, parallel_at=root / "documents")


def verify(root: Path, digest: str) -> None:
    if seal(root)[1] != digest:
        raise ValidationError("快照文件缺失或内容已损坏，无法切换")


def publication_file_paths(
    upload_dir: str, source_id: str, document_id: str, storage_path: str,
    parsed_path: str | None, installation_id: str | None,
) -> tuple[Path, Path, Path | None]:
    """Validate the document layout before snapshot or image readers open any files."""
    source_id, doc_id = _id(source_id), _id(document_id)

    def owned(path: str) -> tuple[Path, Path]:
        if not isinstance(path, str) or not path:
            raise ValidationError("文档文件路径无效")
        try:
            root, file = source_location(upload_dir, source_id, path)
        except ValueError as exc:
            raise ValidationError("文档文件不在当前信源目录内") from exc
        return root, _under(root.parent, root.name, *file.relative_to(root).parts)

    source, raw = owned(storage_path)
    upload = raw.parent == source and raw.name.startswith(f"{doc_id}_")
    managed = raw.parent == source / storage_id(doc_id) and (is_managed_original(raw) or raw.name == "snapshot.md")
    candidate = is_publication_directory(raw.parent, source, doc_id)
    installed = installation_id and raw.parent in (
        source / f"octx-{storage_id(_id(installation_id))}", source / f"octx-{installation_id}",
    )
    if not (upload or managed or candidate or installed):
        raise ValidationError("文档存储路径与文档不匹配")
    parsed = owned(parsed_path)[1] if parsed_path is not None else None
    if parsed is not None and parsed != raw:
        # New uploads and bundle restores have a private directory. Legacy
        # uploads share the source root and need a strictly bound parser name.
        restored = candidate and raw.parent.name == "version"
        sibling = parsed.parent == raw.parent and (
            restored or managed or parsed.name.startswith(raw.name + ".parsed.")
            or is_managed_original(raw) and parsed.name.startswith("parsed.")
        )
        if not sibling and not (upload and parsed.parent == source / doc_id):
            raise ValidationError("解析产物与已发布文档不匹配")
    return source, raw, parsed


def _publication_paths(
    source_id: str, documents: list[Document], jobs: list[Job],
) -> dict[str, tuple[Path, Path, Path | None]]:
    publications = {doc.id: doc.published_operation_id for doc in documents}
    parsed_by_document = {}
    for job in jobs:
        payload = job.payload or {}
        operation = ((payload.get("process_request") or {}).get("context") or {}).get("operation_id")
        if not operation or operation != publications.get(job.document_id):
            continue
        if job.source_id not in (None, source_id) or job.document_id in parsed_by_document:
            raise ValidationError("无法唯一确定已发布文档的解析任务")
        parsed_by_document[job.document_id] = (payload.get("parsed_artifact") or {}).get("path")

    result = {}
    legacy: dict[Path, dict[str, list[Path]]] = {}
    for doc in documents:
        if doc.source_id != source_id or not doc.storage_path:
            raise ValidationError("快照缺少当前信源的文档文件")
        source, raw, parsed = publication_file_paths(
            settings.upload_dir, source_id, doc.id, doc.storage_path,
            parsed_by_document.get(doc.id), doc.octx_installation_id,
        )
        if parsed is None and raw.parent == source and not doc.octx_document_id:
            # Older uploads can have an operation ID but no parsed_artifact yet.
            if source not in legacy:
                legacy[source] = {}
                for entry in os.listdir(long_path(source)):
                    filename, marker, _ = entry.rpartition(".parsed.")
                    if marker and entry.endswith(".md"):
                        legacy[source].setdefault(filename, []).append(source / _name(entry))
            matches = legacy[source].get(raw.name, [])
            if len(matches) > 1:
                raise ValidationError("旧文档存在多个解析结果，请重新处理后再创建快照")
            parsed = matches[0] if matches else None
        result[doc.id] = source, raw, parsed
    return result


def markdown_image_files(
    raw: Path, staged: Path, *, copied_assets: Path | None = None, shared: bool = False,
) -> Iterator[tuple[Path, Path]]:
    """Read references from the staged bytes and check each source path before copying."""
    markdown = long_path(staged).read_text(encoding="utf-8-sig")
    paths = markdown_image_paths(markdown, raw, shared=shared)
    for relative in sorted({image.relative for image in paths}, key=Path.as_posix):
        if raw.parent / relative.parts[0] == copied_assets:
            continue
        image = _under(raw.parent, *relative.parts)
        # Uploading a Markdown file alone does not upload the user's local pictures.
        if long_path(image).is_file():
            yield relative, image


def copy_markdown_images(
    raw: Path, destination: Path | None, *, copied_assets: Path | None = None, shared: bool = False,
) -> str | None:
    """Copy only the staged Markdown's own images, or check them in place for a warm switch."""
    staged = (destination or raw.parent) / raw.name
    digest = hashlib.sha256()
    found = False
    for relative, image in markdown_image_files(raw, staged, copied_assets=copied_assets, shared=shared):
        target = _under(destination, *relative.parts) if destination else None
        if target:
            long_path(target.parent).mkdir(mode=0o700, parents=True, exist_ok=True)
        _, checksum = _file(image, target)
        digest.update(relative.as_posix().encode() + b"\0" + bytes.fromhex(checksum))
        found = True
    return digest.hexdigest() if found else None


def _artifacts(root: Path, raw: Path, parsed: Path | None, destination: Path | None = None) -> dict:
    # Validate each distinct parent just before reading it, on the I/O worker.
    _under(root, *raw.parent.relative_to(root).parts)
    if parsed is not None and parsed.parent != raw.parent:
        _under(root, *parsed.parent.relative_to(root).parts)
    if destination:
        long_path(destination).mkdir(mode=0o700, parents=True)
    size, digest = _file(raw, destination / raw.name if destination else None)
    record = {"name": raw.name, "size_bytes": size, "sha256": digest, "parsed": None}
    assets = None
    if parsed is not None:
        record["parsed"] = parsed.name
        if parsed != raw:
            _, record["parsed_sha256"] = _file(parsed, destination / parsed.name if destination else None)
        assets = Path(assets_dir_for(str(parsed)))
        try:
            _stat(assets)
        except FileNotFoundError:
            pass
        else:
            _, record["assets_sha256"] = _tree(assets, destination / assets.name if destination else None)
    if raw.suffix.lower() in {".md", ".markdown"} and raw.parent != root and not raw.parent.name.startswith("octx-"):
        images = copy_markdown_images(raw, destination, copied_assets=assets)
        if images:
            record["markdown_images_sha256"] = images
    return record


def _check_images(parsed: Path) -> None:
    """Check the staged copy once. Later reads verify its content digest."""
    assets = Path(assets_dir_for(str(parsed)))
    names = {assets.name, legacy_asset_name(assets.name)}
    markdown = long_path(parsed).read_text(encoding="utf-8")
    for reference in iter_asset_image_references(markdown):
        parts = reference.parts
        if parts and parts[0] in names:
            image = _under(assets, "images", *parts[1].split("/"))
            if not long_path(image).is_file():
                raise ValidationError("解析图片文件已丢失，无法保存完整快照")


def capture_files(root: Path, source_id: str, documents: list[Document], jobs: list[Job]) -> dict[str, dict]:
    _check_root(root, source_id)
    paths = _publication_paths(source_id, documents, jobs)
    folder = root / "documents"
    long_path(folder).mkdir(mode=0o700)

    def capture(doc_id: str) -> tuple[str, dict]:
        source, raw, parsed = paths[doc_id]
        record = _artifacts(source, raw, parsed, folder / storage_id(doc_id))
        if parsed:
            _check_images(folder / storage_id(doc_id) / parsed.name)
        return doc_id, record

    result = dict(_map_io(capture, paths))
    for doc in documents:
        record = result[doc.id]
        # OCTX owns a controlled Markdown body even when there was no original PDF.
        record["markdown_only"] = bool(
            doc.octx_installation_id
            or doc.octx_document_id and (
                record["name"] == "snapshot.md"
                or record["name"] == f"{doc.id}_snapshot.md" and doc.filename != "snapshot.md"
            )
        )
        if not record["markdown_only"] and doc.size_bytes and doc.size_bytes != record["size_bytes"]:
            raise ValidationError("原始文件大小已发生变化，请重新处理后再创建快照")
    return result


def file_manifest(inventory: dict[str, dict]) -> dict:
    """Older readers compare every file-record key. Keep attachment hashes alongside those records."""
    files = {doc_id: record.copy() for doc_id, record in inventory.items()}
    images = {}
    for doc_id, record in files.items():
        if digest := record.pop("markdown_images_sha256", None):
            images[doc_id] = digest
    # Even an empty mapping distinguishes a checked inventory from a pre-attachment snapshot.
    return {"files": files, "markdown_images_sha256": images}


def read_file_manifest(manifest: dict) -> tuple[dict[str, dict], bool]:
    """Rebuild the comparison records without mutating the stored manifest."""
    records = manifest["files"]
    if "markdown_images_sha256" not in manifest:
        # Pre-release snapshots may already have inline hashes. Retain those checks.
        return records, True
    images = manifest["markdown_images_sha256"]
    if not isinstance(images, dict) or not images.keys() <= records.keys():
        raise ValidationError("快照中的 Markdown 图片清单无效")
    inventory = records.copy()
    for doc_id, digest in images.items():
        inventory[doc_id] = {**records[doc_id], "markdown_images_sha256": digest}
    return inventory, False


def _validate_mapping(files: dict[str, dict], document_ids: dict[str, str]) -> None:
    if files.keys() != document_ids.keys() or len(set(document_ids.values())) != len(files):
        raise ValidationError("快照文档映射不完整")


def _check_files(record: dict, actual: dict) -> None:
    if {key: value for key, value in record.items() if key != "markdown_only"} != actual:
        raise ValidationError("快照中的文档或解析产物已损坏")


def verify_cached_files(
    source_id: str,
    files: dict[str, dict],
    document_ids: dict[str, str],
    documents: list[Document],
    jobs: list[Job],
    *,
    legacy: bool = False,
) -> dict[str, str]:
    _validate_mapping(files, document_ids)
    paths = _publication_paths(source_id, documents, jobs)
    if set(paths) != set(document_ids.values()):
        raise ValidationError("缓存文档与快照不匹配")

    def check(old_id: str) -> None:
        actual = _artifacts(*paths[document_ids[old_id]])
        if legacy and "markdown_images_sha256" not in files[old_id]:
            # A parked original may still own safe attachments that the old archive omitted.
            actual.pop("markdown_images_sha256", None)
        _check_files(files[old_id], actual)

    _map_io(check, files)
    return {doc_id: str(parsed) for doc_id, (_, _, parsed) in paths.items() if parsed is not None}


def _restored_dir(source: Path, document_id: str) -> Path:
    return _under(source, storage_id(_id(document_id)), "version")


def restore_files(
    root: Path, source_id: str, files: dict[str, dict], document_ids: dict[str, str],
) -> dict[str, dict]:
    _check_root(root, source_id)
    _validate_mapping(files, document_ids)
    source = source_upload_dir(source_id)
    # Original snapshot digests cover the UUID names in the documents tree.
    legacy = root.parent.parent != source or root.name != storage_id(root.name)

    def restore(old_id: str) -> tuple[str, dict]:
        record = files[old_id]
        directory = root / "documents" / (_id(old_id) if legacy else storage_id(_id(old_id)))
        raw = directory / _name(record["name"])
        parsed = directory / _name(record["parsed"]) if record["parsed"] is not None else None
        destination = _restored_dir(source, document_ids[old_id])
        _check_files(record, _artifacts(root, raw, parsed, destination))
        return old_id, {
            "storage_path": str(destination / raw.name),
            "parsed_path": str(destination / parsed.name) if parsed else None,
            "size_bytes": record["size_bytes"],
        }

    return dict(_map_io(restore, files))


def remove_restored_files(source_id: str, document_ids: list[str]) -> None:
    source = source_upload_dir(source_id)
    for document_id in document_ids:
        destination = _restored_dir(source, document_id)
        remove_path_strict(long_path(destination))
        parent = long_path(destination.parent)
        if parent.exists() and not any(parent.iterdir()):
            parent.rmdir()


def remove_snapshot(source_id: str, snapshot_id: str) -> None:
    remove_path_strict(long_path(snapshot_dir(source_id, snapshot_id)))

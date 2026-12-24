"""Portable image vectors for the outer knowledge ZIP, independent of SAG's OCTX roles."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sag_api.core.config import Settings
from sag_api.core.error_taxonomy import ErrorCode
from sag_api.core.errors import ConflictError, ValidationError
from sag_api.core.paths import long_path
from sag_api.octx.storage import FileSignature
from sag_api.parsing.document_paths import original_name
from sag_api.parsing.mineru_artifacts import assets_dir_for
from sag_api.sag import image_index_store as store
from sag_api.sag import image_vectors as images
from sag_api.sag.image_candidates import ImageScan, scan_document_images
from sag_api.sag.image_vector_compatibility import build_image_vector_profile, profile_mismatch, valid_profile
from sag_api.sag.image_vectors import AssetKey

_FILENAME = "image-vectors.arrow"
_VERSION = 1
_BATCH = store.IMAGE_BATCH_SIZE
_INPUTS = b"aim.image.inputs.v1"
_BINDING = b"aim.image.batch.v1"


def _invalid() -> ValidationError:
    return ValidationError("知识包图片向量文件或解析图片无效", code=ErrorCode.KNOWLEDGE_BUNDLE_INVALID)


def _schema(dimensions: int):
    import pyarrow as pa

    return pa.schema([
        ("snapshot_document_id", pa.string()), ("assets_dir", pa.string()), ("image_path", pa.string()),
        ("input_fingerprint", pa.string()), ("vector", pa.list_(pa.float32(), dimensions)),
    ])


def _batch_binding(profile: dict | None, batch, inputs: bytes) -> bytes:
    # Bind the row order to the metadata. A length check alone misses swapped digests.
    columns = [batch.column(i).to_pylist() for i in range(4)]
    binding = hashlib.sha256(json.dumps([profile, columns], sort_keys=True, separators=(",", ":")).encode())
    binding.update(inputs)
    vectors = batch.column(4)
    values = vectors.flatten()
    dimensions = profile["schema_dimensions"] if profile else vectors.type.list_size
    if values.null_count or len(values) != batch.num_rows * dimensions:
        raise _invalid()
    binding.update(values.buffers()[1].slice(values.offset * 4, len(values) * 4))
    return binding.digest()


def _read_batch(reader, index: int, profile: dict | None) -> tuple[Any, bytes | None, bytes]:
    batch, metadata = reader.get_batch_with_custom_metadata(index)
    batch.validate(full=True)
    if not 0 < batch.num_rows <= _BATCH:
        raise _invalid()
    if profile is None:
        # Legacy archives have no portable metadata. Bind their rows in memory only.
        if metadata is not None and (metadata.get_all(_INPUTS) or metadata.get_all(_BINDING)):
            raise _invalid()
        return batch, None, _batch_binding(None, batch, b"")
    if metadata is None:
        raise _invalid()
    inputs = metadata.get_all(_INPUTS)
    if len(inputs) != 1 or len(inputs[0]) != batch.num_rows * 32:
        raise _invalid()
    binding = _batch_binding(profile, batch, inputs[0])
    if metadata.get_all(_BINDING) != [binding]:
        raise _invalid()
    return batch, inputs[0], binding


def _parser(document: dict) -> dict:
    return (document.get("original") or {}).get("parser_artifact") or {}


def legacy_markdown_name(root: Path, document: dict) -> str | None:
    """A restored native snapshot can still own its UUID-prefixed Markdown and sidecar."""
    parser = _parser(document)
    filename = parser.get("filename") or ""
    if (
        document.get("parser_provider") != "original" or not parser.get("assets_path")
        or not re.fullmatch(r"[0-9a-f]{32}_[^/\\]+\.(?:md|markdown)", filename, re.I)
        or filename[33:] != document.get("filename")
    ):
        return None
    # Only the same input can use the native attachment rules. Both paths have
    # already been bound to this document by the exporter or archive validator.
    with (
        long_path(root / document["original"]["path"]).open("rb") as raw,
        long_path(root / parser["path"]).open("rb") as parsed,
    ):
        if hashlib.file_digest(raw, "sha256").digest() == hashlib.file_digest(parsed, "sha256").digest():
            return filename
    return None


def _scan(root: Path, source_id: str, document: dict, stop: threading.Event | None = None) -> ImageScan:
    """Scan the bytes in the verified archive, never fall back to a live upload."""
    parser = _parser(document)
    if not parser:
        return ImageScan()
    parsed = root / parser["path"]
    filename = parser.get("filename") or parsed.name
    # A native Markdown upload may be recorded as its own parser result.
    # Without a sidecar, its relative links do not name published image files.
    if Path(filename).suffix.lower() not in {".md", ".markdown"} or (
        document.get("parser_provider") == "original" and not parser.get("assets_path")
    ):
        return ImageScan()
    directory = Path(assets_dir_for(filename)).name
    assets = root / parser["assets_path"] if parser.get("assets_path") else None
    # Import restores these identical names to one file and checks their bytes match.
    native = Path(filename) == Path(original_name(str(document.get("filename") or "document"))) or bool(
        legacy_markdown_name(root, document)
    )

    def resolve(name: str, path: str) -> str | None:
        if stop and stop.is_set():
            raise ConflictError("export cancelled during image scan")
        if assets is None or name != parser.get("assets_filename", assets.name):
            return None
        # The scanner already validated the relative image path and asset name.
        return str(assets / "images" / path)

    try:
        markdown = long_path(parsed).read_text(encoding="utf-8-sig")
    except UnicodeError as error:
        raise _invalid() from error
    return scan_document_images(
        markdown, upload_dir=str(root), source_id=source_id,
        # The ZIP manifest checks every included file. Older exports omitted private images.
        native_markdown=native, allow_missing_native_images=True,
        published_parent=root / "attachments" / str(document["id"]) if native else None,
        publication_id=document.get("publication_id"), expected_assets_dir=directory, resolve_asset=resolve,
    )


def export_images(
    root: Path, source_id: str, documents: list[dict], publications: dict[str, str],
    settings: Settings, stop: threading.Event,
) -> tuple[dict | None, int]:
    """Stream bounded batches per document, omitting stale or ambiguous vectors."""
    import pyarrow as pa

    adapter = images.build_multimodal_embedding_adapter(settings, prepare_only=True)
    profile = build_image_vector_profile(adapter) if adapter is not None else None
    dimensions = settings.effective_embedding_schema_dimensions
    table = (
        store._existing_image_table(settings.effective_data_dir, settings.active_vector_generation)
        if adapter is not None else None
    )
    if table is not None and getattr(table.schema.field("vector").type, "list_size", None) != dimensions:
        table = None
    count = missing = 0
    with ExitStack() as stack:
        writer = None
        for document in documents:
            if stop.is_set():
                raise ConflictError("export cancelled during image vector capture")
            publication = publications[document["id"]]
            scan = _scan(root, source_id, {**document, "publication_id": publication}, stop)
            if adapter is None:
                missing += len(scan.candidates)
                continue
            portable = {}
            fingerprints = images.image_fingerprints(scan, adapter, portable=portable)
            if not scan.complete:
                raise _invalid()
            if not fingerprints:
                continue
            vectors = store.exportable_vectors(
                table, source_id, document["id"], publication, dimensions, fingerprints, scan.referenced_urls,
            )
            missing += len(fingerprints) - len(vectors)
            if not vectors:
                continue
            if writer is None:
                schema = _schema(dimensions)
                stream = stack.enter_context(long_path(root / _FILENAME).open("xb"))
                writer = stack.enter_context(pa.ipc.new_file(stream, schema))
            keys = list(vectors)
            for start in range(0, len(keys), _BATCH):
                if stop.is_set():
                    raise ConflictError("export cancelled during image vector capture")
                batch_keys = keys[start:start + _BATCH]
                rows = [
                    {
                        "snapshot_document_id": document["snapshot_document_id"],
                        "assets_dir": key[0], "image_path": key[1],
                        "input_fingerprint": fingerprints[key], "vector": vectors[key],
                    }
                    for key in batch_keys
                ]
                batch = pa.RecordBatch.from_pylist(rows, schema=schema)
                inputs = b"".join(portable[key] for key in batch_keys)
                writer.write_batch(batch, custom_metadata={
                    _INPUTS: inputs, _BINDING: _batch_binding(profile, batch, inputs),
                })
                count += len(rows)
    if not count:
        return None, missing
    return {
        "version": _VERSION, "path": f"sources/{root.name}/{_FILENAME}", "count": count, "dimensions": dimensions,
        "portable": profile,
    }, missing


@dataclass
class ImageCache:
    """The upload owns the data. Keep only validated row identities and batch locations in memory."""

    path: Path
    dimensions: int
    signature: FileSignature
    profile: dict | None = None
    fingerprints: dict[str, dict[AssetKey, str]] = field(default_factory=dict)
    portable: dict[str, dict[AssetKey, bytes]] = field(default_factory=dict)
    batches: dict[str, list[tuple[int, bytes]]] = field(default_factory=dict)

    def load(self, snapshot_id: str) -> dict[AssetKey, list[float]]:
        import pyarrow as pa

        if snapshot_id not in self.batches:
            return {}
        vectors = {}
        try:
            if FileSignature.from_path(self.path) != self.signature:
                raise _invalid()
            with self.path.open("rb") as stream:
                reader = pa.ipc.open_file(stream)
                if reader.schema != _schema(self.dimensions):
                    raise _invalid()
                for index, expected in self.batches[snapshot_id]:
                    # Different documents can share the same parser directory and image names.
                    batch, _, binding = _read_batch(reader, index, self.profile)
                    if binding != expected:
                        raise _invalid()
                    for row in batch.to_pylist():
                        vectors[row["assets_dir"], row["image_path"]] = row["vector"]
        except (OSError, ValueError, TypeError, IndexError, OverflowError, pa.ArrowException) as error:
            raise _invalid() from error
        return vectors

    def verified_vectors(
        self, snapshot_id: str, plan: images.ImageIndexPlan, matched: dict[AssetKey, str],
    ) -> dict[AssetKey, list[float]]:
        """Never let a cache read failure turn a confirmed reuse into a provider call."""
        needed = matched.keys() & {(item.assets_dir, item.image_path) for item in plan.pending}
        if not needed:
            return {}
        vectors = self.load(snapshot_id)
        if any(not store.valid_image_vector(vectors.get(key), plan.dimensions) for key in needed):
            raise _invalid()
        return {key: vectors[key] for key in needed}


def inspect_cache(
    root: Path, source: dict, documents: list[dict], *, allowed: bool, max_rows: int,
) -> ImageCache | None:
    """Validate before decisions and again after extracting the confirmed upload."""
    import pyarrow as pa

    path = long_path(root / _FILENAME)
    if "image_vectors" not in source and not path.exists():
        return None
    info = source.get("image_vectors")
    if (
        not allowed or not isinstance(info, dict) or type(info.get("version")) is not int or info["version"] != _VERSION
        or info.get("path") != f"sources/{root.name}/{_FILENAME}" or not path.is_file()
        or type(info.get("dimensions")) is not int or not 0 < info["dimensions"] <= 65536
        or type(info.get("count")) is not int or not 0 < info["count"] <= max_rows
        or info["count"] > path.stat().st_size // (4 * info["dimensions"])
    ):
        raise _invalid()
    if "portable" in info and not valid_profile(info["portable"], info["dimensions"]):
        raise _invalid()
    cache = ImageCache(path, info["dimensions"], FileSignature.from_path(path), info.get("portable"))
    by_id = {doc["snapshot_document_id"]: _parser(doc) for doc in documents}
    count = 0
    try:
        with path.open("rb") as stream:
            reader = pa.ipc.open_file(stream)
            if reader.schema != _schema(cache.dimensions) or reader.num_record_batches > info["count"]:
                raise _invalid()
            for index in range(reader.num_record_batches):
                batch, inputs, binding = _read_batch(reader, index, cache.profile)
                if count + batch.num_rows > info["count"]:
                    raise _invalid()
                snapshot_id = batch.column(0)[0].as_py()
                parser = by_id.get(snapshot_id)
                if not parser or not parser.get("assets_path"):
                    raise _invalid()
                cache.batches.setdefault(snapshot_id, []).append((index, binding))
                seen = cache.fingerprints.setdefault(snapshot_id, {})
                for offset, row in enumerate(batch.to_pylist()):
                    key = row["assets_dir"], row["image_path"]
                    fingerprint = row["input_fingerprint"]
                    if (
                        row["snapshot_document_id"] != snapshot_id or key in seen
                        or key[0] != parser.get("assets_filename") or not key[1]
                        or not re.fullmatch("[0-9a-f]{64}", fingerprint or "")
                        or not store.valid_image_vector(row["vector"], cache.dimensions)
                    ):
                        raise _invalid()
                    seen[key] = fingerprint
                    if inputs is not None:
                        cache.portable.setdefault(snapshot_id, {})[key] = inputs[offset * 32:(offset + 1) * 32]
                count += batch.num_rows
    except (OSError, ValueError, TypeError, OverflowError, pa.ArrowException) as error:
        raise _invalid() from error
    if count != info["count"]:
        raise _invalid()
    return cache


def match_images(
    cache: ImageCache | None, snapshot_id: str, adapter: Any, local: dict[AssetKey, str],
    portable: dict[AssetKey, bytes], *, reuse_enabled: bool,
) -> tuple[dict[AssetKey, str], Counter[str]]:
    """Authorize only verified ZIP rows, always under the destination's local fingerprint."""
    if not reuse_enabled:
        return {}, Counter(reuse_disabled=len(local))
    if cache is None:
        return {}, Counter(vector_missing=len(local))
    mismatch = None
    if cache.profile:
        mismatch = profile_mismatch(cache.profile, build_image_vector_profile(adapter))
    elif cache.dimensions != adapter.config.schema_dimensions:
        mismatch = "schema_dimension_mismatch"
    cached = cache.fingerprints.get(snapshot_id, {})
    inputs = cache.portable.get(snapshot_id, {})
    matched = {}
    reasons = Counter()
    for key, fingerprint in local.items():
        if key not in cached:
            reasons["vector_missing"] += 1
        elif mismatch:
            reasons[mismatch] += 1
        elif cache.profile and inputs[key] != portable[key]:
            reasons["input_changed"] += 1
        elif not cache.profile and cached[key] != fingerprint:
            reasons["legacy_fingerprint_mismatch"] += 1
        else:
            matched[key] = fingerprint
    return matched, reasons


def preview_images(
    root: Path, source_id: str, documents: list[dict], cache: ImageCache | None,
    settings: Settings, *, originals: bool,
) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
    """Compute expected reuse against local, credential-free inputs. Never call a model here."""
    summary = {"status": "empty", "total": 0, "reused": 0, "rebuilt": 0}
    digests, reuse_digests = {}, {}
    reasons = Counter()
    if not originals or not any(document.get("original") for document in documents):
        return {**summary, "status": "no_originals"}, digests, reuse_digests
    adapter = images.build_multimodal_embedding_adapter(settings, prepare_only=True)
    total = reused = 0
    for document in documents:
        snapshot_id = document["snapshot_document_id"]
        cached = cache.fingerprints.get(snapshot_id, {}) if cache else {}
        if adapter is None and not cached and not _parser(document).get("assets_path"):
            continue
        scan = _scan(root, source_id, document)
        if cached.keys() - scan.referenced_urls.keys() or (cached and not scan.complete):
            raise _invalid()
        if adapter is None:
            total += len(scan.candidates)
            continue
        portable = {}
        fingerprints = images.image_fingerprints(scan, adapter, portable=portable if cache and cache.profile else None)
        if not scan.complete:
            raise _invalid()
        if not fingerprints:
            continue
        matched, missing = match_images(
            cache, snapshot_id, adapter, fingerprints, portable, reuse_enabled=settings.octx_arrow_vector_reuse_enabled,
        )
        digests[snapshot_id] = images.image_manifest_digest(fingerprints)
        reuse_digests[snapshot_id] = images.image_manifest_digest(matched)
        total += len(fingerprints)
        reused += len(matched)
        reasons.update(missing)
    if total and adapter is None:
        return {**summary, "status": "disabled", "total": total}, digests, reuse_digests
    if total:
        summary = {"status": "enabled", "total": total, "reused": reused, "rebuilt": total - reused}
        if reasons:
            summary["rebuild_reasons"] = dict(reasons)
    return summary, digests, reuse_digests

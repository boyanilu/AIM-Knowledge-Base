from __future__ import annotations

import gc
import hashlib
import json
import logging
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import aimlab.sag.core.adapters as adapters
from aimlab.sag import pipeline
from aimlab.sag.multimodal import is_qwen_vl_embedding
from octx import vector_profile_fingerprint

logger = logging.getLogger(__name__)

ROLE_TARGETS = {
    "chunk.heading": "chunk_heading",
    "chunk.content": "chunk_content",
    "event.title": "event_title",
    "event.content": "event_content",
    "entity.name": "entity_name",
    "event_entity.relation": "event_entity_relation",
}

ROLE_RECIPES: dict[str, dict[str, Any]] = {
    "chunk.heading": {
        "fields": ["heading"],
        "separator": "",
        "fallback": {"fields": ["text"], "separator": ""},
    },
    "chunk.content": {"fields": ["text"], "separator": ""},
    "event.title": {"fields": ["title"], "separator": ""},
    "event.content": {"fields": ["title", "content"], "separator": "\n\n"},
    "entity.name": {"fields": ["name"], "separator": ""},
    "event_entity.relation": {"fields": ["description"], "separator": ""},
}

ROLE_STORAGE = {
    "chunk.heading": ("source_chunks", "heading_vector"),
    "chunk.content": ("source_chunks", "content_vector"),
    "event.title": ("event_vectors_wide", "title_vector"),
    "event.content": ("event_vectors_wide", "content_vector"),
    "entity.name": ("entity_vectors", "vector"),
    "event_entity.relation": ("event_entity_vectors", "vector"),
}

# The public input helpers already exist on aimlab-sag 0.1.1. Versioned
# descriptors were added later without changing their native role semantics.
NATIVE_INPUT_VERSION = getattr(pipeline, "NATIVE_EMBEDDING_INPUT_VERSION", "sag.native.v1")
RECIPE_IDS = {role: f"{NATIVE_INPUT_VERSION}.{role.replace('.', '-')}/2" for role in ROLE_TARGETS}
INPUT_FIELDS = ("input_version", "input_formatter", "input_max_tokens")
_CANONICALIZATION = {
    "encoding": "UTF-8",
    "unicode_normalization": "NFC",
    "newline": "LF",
    "null_as": "",
    "trim": False,
}

_VECTOR_IDENTITY_KEY = "octx_vector_identity"
_VECTOR_IDENTITY_STATE_KEY = "octx_vector_identity_state"
_EMPTY = "empty"
_KNOWN = "known"
_MIXED = "mixed"


def _canonical_text(value: object) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return unicodedata.normalize("NFC", text)


def _field(record: dict[str, Any], path: str) -> object:
    value: object = record
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def render_role_input(role: str, record: dict[str, Any]) -> str:
    return render_recipe_input(ROLE_RECIPES[role], record)


def render_recipe_input(recipe: dict[str, Any], record: dict[str, Any]) -> str:
    """Render one vector input from the declarative recipe carried by OCTX."""

    def render(group: dict[str, Any]) -> str:
        return str(group["separator"]).join(_canonical_text(_field(record, name)) for name in group["fields"])

    rendered = render(recipe)
    fallback = recipe.get("fallback")
    return render(fallback) if rendered == "" and isinstance(fallback, dict) else rendered


def input_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _formatter_version() -> str:
    describe = getattr(adapters, "embedding_formatter_version", None)
    return describe() if describe else "aimlab-sag.0.1.1/legacy"


def exchange_input_hash(
    role: str, record: dict[str, Any], *, identity: dict | None, original_input: str | None = None,
) -> str | None:
    """Only bind a vector if the OCTX recipe reproduces its actual encoder input.

    OCTX 0.1 cannot describe per-row truncation, local relation IDs or arbitrary
    text normalization. Omit just those rows and let the recipient regenerate them.
    """
    rendered = render_role_input(role, record)
    if role.startswith("chunk."):
        heading, body = pipeline.chunk_embedding_inputs(record.get("heading"), record.get("text"))
        restored = heading if role == "chunk.heading" else body
    elif role.startswith("event."):
        title, body = pipeline.event_embedding_inputs(str(record.get("title") or "")[:255], record.get("content"))
        restored = title if role == "event.title" else body
    elif role == "entity.name":
        restored = record.get("name")
    else:
        # Local event/entity IDs are remapped when the package is installed.
        restored = record.get("description")
    if not rendered or rendered != restored or (original_input is not None and original_input != rendered):
        return None
    budget = (identity or {}).get("input_max_tokens", 0)
    if type(budget) is not int or budget < 0:
        return None
    if budget and adapters.truncate_for_embedding(rendered, budget) != rendered:
        return None
    return input_sha256(rendered)


def normalize_embedding_model_name(model: str | None) -> str:
    """Normalize an embedding model name by stripping provider prefixes and case."""
    return str(model or "").strip().rsplit("/", 1)[-1].casefold()


def _embedding_provider(embedding_client: Any) -> str:
    model = str(getattr(embedding_client, "model", ""))
    return "dashscope" if is_qwen_vl_embedding(model) else "openai-compatible"


def model_fingerprint(embedding_client: Any) -> str:
    provider = _embedding_provider(embedding_client)
    identity = {
        "implementation": f"{provider}/1",
        "model": normalize_embedding_model_name(getattr(embedding_client, "model", "")),
        "dimensions": getattr(embedding_client, "dimensions", None),
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    return "sag-config:sha256:" + hashlib.sha256(encoded).hexdigest()


def embedding_identity(embedding_client: Any, *, include_input: bool = True) -> dict[str, Any] | None:
    dimensions = getattr(embedding_client, "dimensions", None)
    model = str(getattr(embedding_client, "model", "")).strip()
    if not model or dimensions is None:
        return None
    identity = {
        "provider": _embedding_provider(embedding_client),
        "model": model,
        "model_fingerprint": model_fingerprint(embedding_client),
        "dimensions": int(dimensions),
        "dtype": "float32",
        "normalized": False,
    }
    if include_input:
        identity.update(
            input_version=NATIVE_INPUT_VERSION,
            input_formatter=_formatter_version(),
            input_max_tokens=int(getattr(embedding_client, "max_tokens", 0) or 0),
        )
    return identity


def _configured_dimension(settings: Any) -> int | None:
    """当前配置生效的向量维度；完全拿不到时为 None。

    0.13.0 起 schema 维度是建库与返回向量校验的唯一依据，且 SAG 总会为它取到具体
    值（未配置时默认 1024）——「向量空间未知」这个状态已经不存在。因此优先取生效
    值；只带旧字段的桩对象（如测试替身）才走显式字段回退，全都缺失时返回 None 并
    保守地禁用复用。
    """
    for attribute in (
        "effective_embedding_schema_dimensions",
        "embedding_request_dimensions",
        "embedding_schema_dimensions",
        "embedding_dimensions",
    ):
        value = getattr(settings, attribute, None)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def configured_embedding_identity(settings: Any, *, include_input: bool = True) -> dict[str, Any] | None:
    """由当前配置解析 embedding 身份，供 OCTX 向量复用比对。

    身份必须来自配置：``engine.resources.embedding`` 是
    ``LimitedEmbeddingAdapter``，它不代理 ``model`` / ``base_url`` / 维度，
    从运行时对象读取只会拿到默认值（并且不会报错）。
    """
    class Configuration:
        model = settings.embedding_model
        base_url = settings.effective_embedding_base_url
        dimensions = _configured_dimension(settings)
        max_tokens = getattr(settings, "embedding_max_tokens", 0)

    return embedding_identity(Configuration(), include_input=include_input)


def initialize_vector_identity_state(
    source_config: dict[str, Any] | None,
) -> dict[str, Any]:
    """Mark a brand-new source partition as empty without mutating its config."""
    initialized = dict(source_config or {})
    initialized[_VECTOR_IDENTITY_STATE_KEY] = _EMPTY
    initialized.pop(_VECTOR_IDENTITY_KEY, None)
    return initialized


def _complete_vector_identity(identity: dict[str, Any] | None) -> bool:
    if not isinstance(identity, dict):
        return False
    try:
        dimensions = int(identity.get("dimensions") or 0)
    except (TypeError, ValueError):
        return False
    return bool(
        str(identity.get("model") or "").strip()
        and dimensions > 0
        and identity.get("dtype") == "float32"
        and isinstance(identity.get("normalized"), bool)
        and (identity.get("revision") or identity.get("model_fingerprint"))
    )


def vector_identities_compatible(
    left: dict[str, Any] | None,
    right: dict[str, Any] | None,
) -> bool:
    """Check whether two vector identities represent the same embedding space."""
    if not (_complete_vector_identity(left) and _complete_vector_identity(right)):
        return False
    assert left is not None and right is not None
    if normalize_embedding_model_name(left.get("model")) != normalize_embedding_model_name(right.get("model")):
        return False
    if int(left["dimensions"]) != int(right["dimensions"]):
        return False
    if left.get("dtype") != right.get("dtype") or left.get("normalized") != right.get("normalized"):
        return False
    left_revision = left.get("revision")
    right_revision = right.get("revision")
    if left_revision or right_revision:
        return left_revision == right_revision
    return True


def shared_vector_identity(identities: Sequence[dict[str, Any] | None]) -> dict[str, Any] | None:
    """A single role profile must describe every selected publication."""
    if not identities or not _complete_vector_identity(identities[0]):
        return None
    first = identities[0]
    assert first is not None
    if any(
        other is None or not vector_identities_compatible(first, other)
        or any(first.get(key) != other.get(key) for key in INPUT_FIELDS)
        for other in identities[1:]
    ):
        return None
    return first


def export_vector_identity(identities: Sequence[dict[str, Any] | None]) -> dict[str, Any] | None:
    """Historical model metadata alone cannot establish the input used to build a vector."""
    identity = shared_vector_identity(identities)
    if not identity or identity.get("input_version") != NATIVE_INPUT_VERSION:
        return None
    budget = identity.get("input_max_tokens")
    if type(budget) is not int or budget < 0 or identity.get("input_formatter") != _formatter_version():
        return None
    return identity


def _assign_vector_identity_config(source: Any, updated: dict[str, Any]) -> bool:
    current = dict(getattr(source, "config", None) or {})
    if current == updated:
        return False
    source.config = updated
    return True


def apply_vector_identity_record(source: Any, identity: dict[str, Any] | None) -> bool:
    """Conservatively observe one successful document vector write."""
    current = dict(getattr(source, "config", None) or {})
    state = current.get(_VECTOR_IDENTITY_STATE_KEY)
    recorded = current.get(_VECTOR_IDENTITY_KEY)

    # Existing records produced before the state marker are trustworthy; an
    # entirely absent legacy record is unknown and must never be promoted by a
    # partial document observation.
    if state is None:
        state = _KNOWN if isinstance(recorded, dict) else _MIXED

    if state == _EMPTY and _complete_vector_identity(identity):
        current[_VECTOR_IDENTITY_STATE_KEY] = _KNOWN
        current[_VECTOR_IDENTITY_KEY] = dict(identity or {})
    elif (
        state == _KNOWN
        and isinstance(recorded, dict)
        and shared_vector_identity([recorded, identity])
    ):
        current[_VECTOR_IDENTITY_STATE_KEY] = _KNOWN
        current[_VECTOR_IDENTITY_KEY] = recorded
    else:
        current[_VECTOR_IDENTITY_STATE_KEY] = _MIXED
        current.pop(_VECTOR_IDENTITY_KEY, None)
    return _assign_vector_identity_config(source, current)


def reconcile_vector_identity_records(
    source: Any,
    identities: list[dict[str, Any] | None],
) -> bool:
    """Derive the export identity from every qualified published document.

    Legacy documents have ``None`` until they are reprocessed.  A source can
    therefore recover from ``mixed`` only after every exported document has a
    complete, identical identity; one unknown or different document keeps
    reuse disabled.
    """
    current = dict(getattr(source, "config", None) or {})
    if not identities:
        current[_VECTOR_IDENTITY_STATE_KEY] = _EMPTY
        current.pop(_VECTOR_IDENTITY_KEY, None)
        return _assign_vector_identity_config(source, current)

    first = shared_vector_identity(identities)
    if first is not None:
        current[_VECTOR_IDENTITY_STATE_KEY] = _KNOWN
        current[_VECTOR_IDENTITY_KEY] = dict(first)
    else:
        current[_VECTOR_IDENTITY_STATE_KEY] = _MIXED
        current.pop(_VECTOR_IDENTITY_KEY, None)
    return _assign_vector_identity_config(source, current)


def replace_vector_identity_record(source: Any, identity: dict[str, Any] | None) -> bool:
    """Record the identity after a complete active partition replacement."""
    current = dict(getattr(source, "config", None) or {})
    if _complete_vector_identity(identity):
        current[_VECTOR_IDENTITY_STATE_KEY] = _KNOWN
        current[_VECTOR_IDENTITY_KEY] = dict(identity or {})
    else:
        current[_VECTOR_IDENTITY_STATE_KEY] = _MIXED
        current.pop(_VECTOR_IDENTITY_KEY, None)
    return _assign_vector_identity_config(source, current)


def vector_profile(role: str, embedding_client: Any, dimensions: int) -> dict[str, Any]:
    identity = embedding_identity(embedding_client)
    if identity is None:
        raise ValueError("embedding identity is incomplete")
    return vector_profile_from_identity(role, identity, dimensions)


def vector_profile_from_identity(
    role: str,
    identity: dict[str, Any] | None,
    dimensions: int,
    *,
    coverage: str = "complete",
) -> dict[str, Any]:
    common: dict[str, Any] = {
        "role": role,
        "dimensions": dimensions,
        "dtype": "float32",
        "coverage": coverage,
        "recipe_id": RECIPE_IDS[role],
        "recipe": {**ROLE_RECIPES[role], **_CANONICALIZATION},
        "input_hash_algorithm": "sha256",
    }
    try:
        identity_dimensions = int(identity.get("dimensions") or 0) if isinstance(identity, dict) else 0
    except (TypeError, ValueError):
        identity_dimensions = 0
    compatible = (
        isinstance(identity, dict)
        and str(identity.get("model") or "").strip()
        and identity_dimensions == dimensions
        and identity.get("dtype") == "float32"
        and isinstance(identity.get("normalized"), bool)
        and bool(identity.get("revision") or identity.get("model_fingerprint"))
    )
    if not compatible:
        return {**common, "reuse_policy": "rebuild_required"}
    profile = {
        **common,
        "model": str(identity["model"]),
        "normalized": bool(identity["normalized"]),
    }
    for field in ("provider", "revision", "model_fingerprint"):
        value = identity.get(field)
        if value:
            profile[field] = str(value)
    profile["fingerprint"] = vector_profile_fingerprint(profile)
    return profile


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        return [dict(json.loads(line)) for line in handle if line.strip()]


def _float_vector(value: Any) -> list[float]:
    if isinstance(value, list) and all(isinstance(item, float) for item in value):
        return value
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, (list, tuple)) and hasattr(value, "tolist"):
        value = value.tolist()
    if not isinstance(value, (list, tuple)):
        raise TypeError("stored vector is not an array")
    if any(item is None for item in value):
        return []
    return [float(item) for item in value]


def _vector_array(values: list[list[float]], *, dimension: int):
    import pyarrow as pa

    return pa.array(values, type=pa.list_(pa.float32(), dimension))


def valid_arrow_vectors(column: Any, dimensions: int) -> Any:
    """Vectorized equivalent of SAG's float32 cosine check, including sliced batches."""
    import numpy as np
    import pyarrow as pa

    if (
        dimensions < 1 or not pa.types.is_fixed_size_list(column.type)
        or column.type.list_size != dimensions or not pa.types.is_float32(column.type.value_type)
    ):
        raise ValueError("Invalid vector dimensions or storage type")
    values = column.values.slice(column.offset * dimensions, len(column) * dimensions)
    matrix = values.to_numpy(zero_copy_only=False).reshape(len(column), dimensions)
    with np.errstate(over="ignore", under="ignore", invalid="ignore"):
        norms = np.square(matrix).sum(axis=1, dtype=np.float64).astype(np.float32)
    return column.is_valid().to_numpy(zero_copy_only=False) & np.isfinite(norms) & (norms > 0)


def _normalize_arrow_vector_column(vectors: Any):
    """Accept fixed or uniformly sized Arrow float32 vectors without Python materialization."""
    import pyarrow as pa
    import pyarrow.compute as pc

    if vectors.null_count:
        raise ValueError("Stored vector column contains null values")
    if pa.types.is_fixed_size_list(vectors.type):
        if not pa.types.is_float32(vectors.type.value_type):
            raise ValueError("Stored vector column must use float32")
        return vectors
    if not (pa.types.is_list(vectors.type) or pa.types.is_large_list(vectors.type)):
        raise ValueError("Stored vector column has an unsupported type")
    if not pa.types.is_float32(vectors.type.value_type):
        raise ValueError("Stored vector column must use float32")
    lengths = pc.list_value_length(vectors)
    minimum = pc.min(lengths).as_py()
    maximum = pc.max(lengths).as_py()
    if minimum is None or minimum < 1 or minimum != maximum:
        raise ValueError("Stored vector column has inconsistent dimensions")
    return pa.FixedSizeListArray.from_arrays(vectors.flatten(), int(minimum))


def _role_records(workspace: Path) -> dict[str, list[tuple[str, dict[str, Any]]]]:
    chunks = _read_jsonl(workspace / "data/chunks.jsonl")
    events = _read_jsonl(workspace / "data/events.jsonl")
    entities = _read_jsonl(workspace / "data/entities.jsonl")
    relations = _read_jsonl(workspace / "relations/event-entities.jsonl")
    relation_records = [
        (f"event_entity:{relation['event_id']}:{relation['entity_id']}", relation)
        for relation in relations
    ]
    return {
        "chunk.heading": [(str(record["id"]), record) for record in chunks],
        "chunk.content": [(str(record["id"]), record) for record in chunks],
        "event.title": [(str(record["id"]), record) for record in events],
        "event.content": [(str(record["id"]), record) for record in events],
        "entity.name": [(str(record["id"]), record) for record in entities],
        "event_entity.relation": relation_records,
    }


async def _fetch_vector_fields(
    vector_store: Any,
    index: str,
    record_ids: list[str],
    fields: list[str],
    *,
    routing: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Small projections for validation and older public adapter implementations."""
    if not record_ids:
        return {}
    reader = getattr(vector_store, "read_vector_batches", None)
    if callable(reader):
        rows = {}
        async for batch in reader(
            index, [name for name in fields if name != "data_source_id"],
            ids=record_ids, data_source_id=routing, batch_size=len(record_ids),
        ):
            for row in batch.to_pylist():
                rows[row["id"]] = row
        return rows
    custom = getattr(vector_store, "fetch_vector_fields", None)
    if callable(custom):
        return dict(await custom(index, record_ids, fields))
    return {
        row.id: {name: row.vectors.get(name, row.payload.get(name)) for name in ("data_source_id", *fields)}
        for row in await vector_store.get_many(index, record_ids)
    }


async def _iter_vector_batches(
    vector_store: Any,
    index: str,
    vector_field: str,
    *,
    role: str,
    routing: str | None,
    batch_size: int,
    manifest: Any = None,
    records_by_local_id: dict[str, tuple[str, dict[str, Any]]] | None = None,
    identity: dict[str, Any] | None = None,
):
    """Keep OCTX ID and recipe mapping here. Storage owns projections and partition scans."""
    import pyarrow as pa
    import pyarrow.compute as pc

    seen: set[str] = set()

    async def read_batches():
        if routing and adapters.has_capability(vector_store, adapters.Capability.VECTOR_SCAN):
            async for batch in vector_store.read_vector_batches(
                index, [vector_field], data_source_id=routing, batch_size=batch_size,
            ):
                yield batch
            return

        if manifest is not None:
            groups = (
                [local_id for local_id, _, _ in group]
                for group in manifest.iter_batches(role, batch_size=batch_size)
            )
        else:
            local_ids = list(records_by_local_id or {})
            groups = (local_ids[offset:offset + batch_size] for offset in range(0, len(local_ids), batch_size))
        for keys in groups:
            # Manifest pages and dictionary keys are disjoint. Retain deduplication
            # across Arrow chunks of one read without retaining the entire manifest.
            seen.clear()
            reader = getattr(vector_store, "read_vector_batches", None)
            if callable(reader):
                async for batch in reader(
                    index, [vector_field], ids=keys, data_source_id=routing, batch_size=batch_size,
                ):
                    yield batch
            else:
                rows = await _fetch_vector_fields(vector_store, index, keys, [vector_field], routing=routing)
                pairs = []
                for key in keys:
                    raw = rows.get(key, {}).get(vector_field)
                    if (
                        raw is not None and (value := _float_vector(raw))
                        and (not identity or len(value) == int(identity.get("dimensions") or len(value)))
                    ):
                        pairs.append((key, value))
                if not pairs:
                    continue
                ids, values = zip(*pairs, strict=True)
                yield pa.record_batch({
                    "id": ids,
                    "data_source_id": [rows[key].get("data_source_id", routing) for key in ids],
                    vector_field: _vector_array(list(values), dimension=len(values[0])),
                })

    async for batch in read_batches():
        ids = [str(value) for value in batch.column("id").to_pylist()]
        if manifest is not None:
            selected = manifest.lookup(role, ids)
        else:
            assert records_by_local_id is not None
            selected = {}
            for key in ids:
                if key in records_by_local_id:
                    record_id, record = records_by_local_id[key]
                    digest = exchange_input_hash(role, record, identity=identity)
                    if digest is not None:
                        selected[key] = (record_id, digest)
        # Apply the same row selection to vectors, record IDs and input hashes.
        vectors = batch.column(vector_field)
        if vectors.null_count == len(vectors):
            continue
        lengths = pc.list_value_length(vectors).to_pylist()
        positions = []
        partitions = batch.column("data_source_id").to_pylist()
        for position, key in enumerate(ids):
            if (
                not lengths[position] or key not in selected or key in seen
                or identity and lengths[position] != int(identity.get("dimensions") or lengths[position])
            ):
                continue
            if routing and partitions[position] != routing:
                continue
            seen.add(key)
            positions.append(position)
        if not positions:
            continue
        if len(positions) != batch.num_rows:
            vectors = pc.take(vectors, pa.array(positions, type=pa.int32()))
        vectors = _normalize_arrow_vector_column(vectors)
        keep = valid_arrow_vectors(vectors, vectors.type.list_size)
        if not keep.all():
            positions = [i for i, valid in zip(positions, keep, strict=True) if valid]
            if not positions:
                continue
            vectors = pc.filter(vectors, pa.array(keep))
        yield [selected[ids[position]] for position in positions], vectors


async def write_existing_vector_payload(
    workspace: str | Path,
    vector_store: Any,
    embedding_client: Any | None,
    *,
    vector_identity: dict[str, Any] | None = None,
    source_ids: dict[str, dict[str, str]] | None = None,
    manifest_path: str | Path | None = None,
    routing: str | None = None,
    batch_size: int = 500,
    on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> set[str]:
    if batch_size < 1:
        raise ValueError("OCTX vector export batch size must be positive")
    if vector_identity is None and embedding_client is not None:
        vector_identity = embedding_identity(embedding_client)
    export_identity = export_vector_identity([vector_identity])
    import pyarrow as pa
    import pyarrow.ipc as ipc

    from sag_api.sag.octx_vector_manifest import VectorExportManifest

    root = Path(workspace)
    vectors_dir = root / "vectors"
    vectors_dir.mkdir(exist_ok=False)
    profiles: list[dict[str, Any]] = []
    written_roles: set[str] = set()
    manifest = VectorExportManifest(manifest_path) if manifest_path is not None else None
    role_rows = _role_records(root) if manifest is None else {role: [] for role in ROLE_TARGETS}
    try:
        for role, rows in role_rows.items():
            role_sources = (source_ids or {}).get(role, {})
            total = manifest.count(role) if manifest is not None else len(rows)
            if total == 0 or (manifest is None and not role_sources):
                continue
            index, vector_field = ROLE_STORAGE[role]
            target = ROLE_TARGETS[role]
            output_path = vectors_dir / f"{target}.arrow"
            sink = pa.OSFile(str(output_path), "wb")
            writer = None
            schema = None
            dimension: int | None = None
            valid = True
            completed = 0
            try:
                rows_by_local_id = None if manifest is not None else {
                    role_sources[record_id]: (record_id, record)
                    for record_id, record in rows if record_id in role_sources
                }
                vector_batches = _iter_vector_batches(
                    vector_store,
                    index,
                    vector_field,
                    role=role,
                    routing=routing,
                    batch_size=batch_size,
                    manifest=manifest,
                    records_by_local_id=rows_by_local_id,
                    identity=vector_identity,
                )
                async for output_records, vector_values in vector_batches:
                    if on_progress is not None:
                        await on_progress(
                            {
                                "phase": "vectors",
                                "kind": role,
                                "completed": completed,
                                "total": total,
                            }
                        )
                    current_dimension = vector_values.type.list_size
                    if dimension is None:
                        dimension = current_dimension
                        schema = pa.schema(
                            [
                                pa.field("record_id", pa.string(), nullable=False),
                                pa.field("input_sha256", pa.string(), nullable=False),
                                pa.field("vector", pa.list_(pa.float32(), dimension), nullable=False),
                            ]
                        )
                        writer = ipc.new_file(sink, schema)
                    if current_dimension != dimension:
                        valid = False
                        break
                    assert writer is not None and schema is not None
                    writer.write_batch(
                        pa.RecordBatch.from_arrays(
                            [
                                pa.array([record_id for record_id, _ in output_records], type=pa.string()),
                                pa.array([input_hash for _, input_hash in output_records], type=pa.string()),
                                vector_values,
                            ],
                            schema=schema,
                        )
                    )
                    completed += len(output_records)
                    if on_progress is not None:
                        await on_progress(
                            {
                                "phase": "vectors",
                                "kind": role,
                                "completed": completed,
                                "total": total,
                            }
                        )
                    del vector_values, output_records
                    gc.collect()
                    pa.default_memory_pool().release_unused()
            except Exception as error:
                valid = False
                logger.warning("OCTX vector role export skipped role=%s error=%s", role, error)
            finally:
                if writer is not None:
                    writer.close()
                sink.close()
            if not valid or dimension is None or not 0 < completed <= total:
                logger.warning(
                    "OCTX vector role export incomplete role=%s exported=%s expected=%s",
                    role,
                    completed,
                    total,
                )
                output_path.unlink(missing_ok=True)
                continue
            profiles.append(vector_profile_from_identity(
                role, export_identity, dimension, coverage="complete" if completed == total else "partial",
            ))
            written_roles.add(role)
    finally:
        if manifest is not None:
            manifest.close()
    if profiles:
        (vectors_dir / "profiles.json").write_text(
            json.dumps({"profiles": profiles}, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
    else:
        vectors_dir.rmdir()
    return written_roles

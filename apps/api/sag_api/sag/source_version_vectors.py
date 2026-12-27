"""Serialize engine float32 batches into local version payloads."""

from __future__ import annotations

from sag_api.sag.octx_vector_protocol import ROLE_STORAGE

# Optional even on a fully published native chunk. An empty BLOB represents
# an intentionally absent heading, not a zero vector or a content embedding.
OPTIONAL_HEADING = "chunk.heading"
Payload = list[tuple[str, str, bytes | memoryview]]


async def vector_batch(vector, roles, ids, partition, *, dimensions: int | None = None) -> Payload | None:
    """Read one complete batch. Verification only needs IDs with required vectors."""
    import pyarrow as pa
    import pyarrow.compute as pc

    if not ids:
        return []
    collection = ROLE_STORAGE[roles[0]][0]
    fields = {role: ROLE_STORAGE[role][1] for role in roles}
    required = [field for role, field in fields.items() if role != OPTIONAL_HEADING]
    batches = [
        batch async for batch in vector.read_vector_batches(
            collection, list(fields.values()) if dimensions is not None else [],
            ids=ids, data_source_id=partition, required_fields=required, batch_size=len(ids),
        )
    ]
    if not batches:
        return None
    rows = pa.Table.from_batches(batches)
    keys = rows["id"].to_pylist()
    if len(keys) != len(ids) or set(keys) != set(ids):
        return None
    if any(value != partition for value in rows["data_source_id"].to_pylist()):
        raise ValueError("Unexpected vector partition")
    if dimensions is None:
        return []

    result: Payload = []
    for role, field in fields.items():
        column = rows[field].combine_chunks()
        if column.null_count and role != OPTIONAL_HEADING:
            return None
        if pa.types.is_list(column.type) and pa.types.is_float32(column.type.value_type):
            # A server projection may have no populated optional heading in this batch.
            column = pc.cast(column, pa.list_(pa.float32(), dimensions))
        if not (
            pa.types.is_fixed_size_list(column.type) and column.type.list_size == dimensions
            and pa.types.is_float32(column.type.value_type)
        ):
            raise ValueError("Invalid source version vector schema")
        values = column.flatten()  # Omits optional null lists. Arrow stores float32 little endian.
        if values.null_count or (len(values) and not pc.all(pc.is_finite(values)).as_py()):
            raise ValueError("Invalid source version vector")
        data = memoryview(values.buffers()[1]) if len(values) else memoryview(b"")
        offset = values.offset * 4
        for key, present in zip(keys, column.is_valid().to_pylist(), strict=True):
            size = dimensions * 4 if present else 0
            result.append((role, key, data[offset:offset + size]))
            offset += size
    return result

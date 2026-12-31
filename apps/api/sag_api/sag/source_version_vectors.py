"""Serialize engine float32 batches into local version payloads."""

from __future__ import annotations

from sag_api.sag.octx_vector_protocol import ROLE_STORAGE, valid_arrow_vectors

# Optional even on a fully published native chunk. An empty BLOB represents
# an intentionally absent heading, not a zero vector or a content embedding.
OPTIONAL_HEADING = "chunk.heading"
Payload = list[tuple[str, str, bytes | memoryview]]


async def vector_batch(vector, roles, ids, partition, *, dimensions: int, verify_only: bool = False) -> Payload | None:
    """Validate a complete page and optionally retain its float32 buffers for the archive."""
    import pyarrow as pa
    import pyarrow.compute as pc

    if not ids:
        return []
    collection = ROLE_STORAGE[roles[0]][0]
    fields = {role: ROLE_STORAGE[role][1] for role in roles}
    required = [field for role, field in fields.items() if role != OPTIONAL_HEADING]
    batches = [
        batch async for batch in vector.read_vector_batches(
            collection, list(fields.values()),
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
    result: Payload = []
    for role, field in fields.items():
        column = rows[field].combine_chunks()
        if column.null_count and role != OPTIONAL_HEADING:
            return None
        if pa.types.is_list(column.type) and pa.types.is_float32(column.type.value_type):
            # A server projection may have no populated optional heading in this batch.
            try:
                column = pc.cast(column, pa.list_(pa.float32(), dimensions))
            except pa.ArrowInvalid:
                return None
        if not (
            pa.types.is_fixed_size_list(column.type) and column.type.list_size == dimensions
            and pa.types.is_float32(column.type.value_type)
        ):
            return None
        valid = valid_arrow_vectors(column, dimensions)
        if role == OPTIONAL_HEADING:
            valid |= column.is_null().to_numpy(zero_copy_only=False)
        if not valid.all():
            return None
        if verify_only:
            continue
        values = column.flatten()  # Omits optional null lists. Arrow stores float32 little endian.
        data = memoryview(values.buffers()[1]) if len(values) else memoryview(b"")
        offset = values.offset * 4
        for key, present in zip(keys, column.is_valid().to_pylist(), strict=True):
            size = dimensions * 4 if present else 0
            result.append((role, key, data[offset:offset + size]))
            offset += size
    return result

"""Read local snapshot vector batches without materializing LanceDB floats in Python."""

from __future__ import annotations

import math
import struct

from aimlab.sag.core.adapters.models import BulkResult, VectorRecord

from sag_api.sag.octx_vector_protocol import ROLE_STORAGE, _fetch_vector_fields, _float_vector, _vector_backend

# Optional even on a fully published native chunk. An empty BLOB represents
# an intentionally absent heading, not a zero vector or a content embedding.
OPTIONAL_HEADING = "chunk.heading"
Payload = list[tuple[str, str, bytes | memoryview]]


class SnapshotVectorBatch(list[VectorRecord]):
    """Already decoded float32 values for fresh IDs in a private partition.

    Other providers receive ordinary VectorRecords. On LanceDB the registered
    adapter calls this inside the SDK's normal write guard and capacity limit.
    """

    async def insert_lance(self, backend, collection: str) -> BulkResult | None:
        import pyarrow as pa
        import pyarrow.compute as pc

        table = await backend._open_table(collection)
        if table is None:
            return None  # Let the provider provision a missing table.
        await backend._cache_schema(table)
        schema = await table.schema()
        # Keep SAG's scalar normalization. Let Arrow handle vector width,
        # conversion and validation in batches instead of looping over floats.
        rows = [backend._normalize_row(table, row.id, row.payload) | row.vectors for row in self]
        batch = pa.Table.from_pylist(rows, schema=schema)
        for role, (index, field) in ROLE_STORAGE.items():
            if index != collection:
                continue
            column = batch[field].combine_chunks()
            if column.null_count and role != OPTIONAL_HEADING:
                raise ValueError("Missing required source version vector")
            values = column.flatten()
            if values.null_count or (len(values) and not pc.all(pc.is_finite(values)).as_py()):
                raise ValueError("Invalid source version vector")
        receipt = await table.merge_insert("id").when_not_matched_insert_all().execute(batch)
        if receipt.num_inserted_rows != len(self):
            raise ValueError("Incomplete source version batch insert")
        return BulkResult(succeeded_ids=tuple(row.id for row in self))


async def _lance_batch(backend, collection, roles, ids, partition, dimensions) -> Payload | None:
    import pyarrow as pa
    import pyarrow.compute as pc

    table = await backend._open_table(collection)
    if table is None:
        return None
    fields = {role: ROLE_STORAGE[role][1] for role in roles}
    quoted = ",".join("'" + key.replace("'", "''") + "'" for key in ids)
    predicate = f"id IN ({quoted})"
    columns = ["id", "data_source_id"]
    if dimensions is None:
        # Fast verification: have Lance check required fields and return only keys.
        for role, field in fields.items():
            if role != OPTIONAL_HEADING:
                predicate += f" AND {field} IS NOT NULL"
    else:
        columns.extend(fields.values())
    rows = await table.query().where(predicate).select(columns).to_arrow()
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


async def vector_batch(vector, roles, ids, partition, *, dimensions: int | None = None) -> Payload | None:
    """Read a complete batch or return None. A check without dimensions only projects metadata."""
    collection = ROLE_STORAGE[roles[0]][0]
    backend = _vector_backend(vector)
    if type(backend).__module__.endswith("lancedb_store"):
        return await _lance_batch(backend, collection, roles, ids, partition, dimensions)

    fields = {role: ROLE_STORAGE[role][1] for role in roles} if dimensions else {}
    rows = await _fetch_vector_fields(vector, collection, ids, ["data_source_id", *fields.values()], routing=partition)
    if rows.keys() != set(ids):
        return None
    if any(row.get("data_source_id") != partition for row in rows.values()):
        raise ValueError("Unexpected vector partition")
    if dimensions is None:
        return []
    pack = struct.Struct(f"<{dimensions}f")
    result: Payload = []
    for key, row in rows.items():
        for role, field in fields.items():
            if row.get(field) is None:
                if role != OPTIONAL_HEADING:
                    return None
                result.append((role, key, b""))
                continue
            numbers = _float_vector(row[field])
            if len(numbers) != dimensions or not all(map(math.isfinite, numbers)):
                raise ValueError("Invalid source version vector")
            result.append((role, key, pack.pack(*numbers)))
    return result

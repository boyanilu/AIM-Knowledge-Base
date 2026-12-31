from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import uuid
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from octx import open_octx, validate_octx, vector_profile_fingerprint

from sag_api.sag.octx_vector_protocol import (
    ROLE_TARGETS,
    embedding_identity,
    exchange_input_hash,
    input_sha256,
    normalize_embedding_model_name,
    render_recipe_input,
    valid_arrow_vectors,
    vector_identities_compatible,
    vector_profile,
    vector_profile_from_identity,
)


def _create_cache(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS vector_reuse_locations (
            role TEXT NOT NULL,
            record_id TEXT NOT NULL,
            batch_index INTEGER NOT NULL,
            row_index INTEGER NOT NULL,
            input_sha256 TEXT NOT NULL,
            PRIMARY KEY(role, record_id)
        );
        CREATE TABLE IF NOT EXISTS vector_reuse_sources (
            role TEXT PRIMARY KEY,
            fingerprint TEXT NOT NULL,
            arrow_path TEXT NOT NULL,
            dimension INTEGER NOT NULL
        );
        """
    )


def _payload(connection: sqlite3.Connection, kind: str, record_id: str) -> dict[str, Any]:
    row = connection.execute(
        "SELECT payload FROM records WHERE kind = ? AND octx_id = ?",
        (kind, record_id),
    ).fetchone()
    if row is None:
        raise ValueError(f"OCTX vector references unknown {kind}: {record_id}")
    return dict(json.loads(row[0]))


def _relation_payload(connection: sqlite3.Connection, record_id: str) -> dict[str, Any]:
    parts = record_id.split(":")
    if len(parts) != 3 or parts[0] != "event_entity":
        raise ValueError(f"invalid OCTX event-entity vector ID: {record_id}")
    event_id, entity_id = parts[1], parts[2]
    row = connection.execute(
        """
        SELECT payload FROM relations
        WHERE kind = 'event_entity' AND left_id = ? AND right_id = ?
        """,
        (event_id, entity_id),
    ).fetchone()
    if row is None:
        raise ValueError(f"OCTX vector references unknown event-entity relation: {record_id}")
    return dict(json.loads(row[0]))


def _input_record(connection: sqlite3.Connection, role: str, record_id: str) -> dict[str, Any]:
    if role.startswith("chunk."):
        return _payload(connection, "chunk", record_id)
    if role.startswith("event."):
        return _payload(connection, "event", record_id)
    if role == "entity.name":
        return _payload(connection, "entity", record_id)
    if role == "event_entity.relation":
        return _relation_payload(connection, record_id)
    raise ValueError(f"unknown OCTX vector role: {role}")


def _extract_payload(package: Any, logical_path: str, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    partial = output_path.with_suffix(output_path.suffix + ".partial")
    partial.unlink(missing_ok=True)
    try:
        with package.open_payload(logical_path) as source, partial.open("xb") as output:
            shutil.copyfileobj(source, output, length=1024 * 1024)
            output.flush()
            os.fsync(output.fileno())
        partial.replace(output_path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def _verified_rows(
    connection: sqlite3.Connection, role: str, profile: dict[str, Any], batch: Any,
    *, local_identity: dict[str, Any] | None = None,
) -> Iterator[tuple[str, str, int]]:
    """Use the same record binding check for the preview and the on-disk reuse index."""
    record_ids = batch.column("record_id").to_pylist()
    hashes = batch.column("input_sha256").to_pylist()
    valid = valid_arrow_vectors(batch.column("vector"), int(profile["dimensions"]))
    for row_index, (record_id, raw_hash) in enumerate(zip(record_ids, hashes, strict=True)):
        if not valid[row_index]:
            continue
        record = _input_record(connection, role, record_id)
        rendered = render_recipe_input(profile["recipe"], record)
        if input_sha256(rendered) != raw_hash:
            raise ValueError("Vector input does not match the structured record")
        if exchange_input_hash(role, record, identity=local_identity) != raw_hash:
            continue
        yield record_id, raw_hash, row_index


def _index_role(
    connection: sqlite3.Connection,
    *,
    role: str,
    profile: dict[str, Any],
    arrow_path: Path,
    local_identity: dict[str, Any] | None = None,
) -> bool:
    import pyarrow as pa
    import pyarrow.ipc as ipc

    connection.execute("DELETE FROM vector_reuse_locations WHERE role = ?", (role,))
    populated = False
    try:
        with pa.memory_map(str(arrow_path), "r") as source:
            reader = ipc.open_file(source)
            vector_index = reader.schema.get_field_index("vector")
            vector_type = reader.schema.field(vector_index).type
            if not pa.types.is_fixed_size_list(vector_type) or not pa.types.is_float32(vector_type.value_type):
                return False
            if vector_type.list_size != int(profile["dimensions"]):
                return False
            for batch_index in range(reader.num_record_batches):
                batch = reader.get_batch(batch_index)
                for record_id, expected_hash, row_index in _verified_rows(
                    connection, role, profile, batch, local_identity=local_identity,
                ):
                    populated = True
                    connection.execute(
                        """
                        INSERT INTO vector_reuse_locations(
                            role, record_id, batch_index, row_index, input_sha256
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (role, record_id, batch_index, row_index, expected_hash),
                    )
    except (OSError, ValueError, sqlite3.IntegrityError):
        return False
    return populated


@dataclass(frozen=True, slots=True)
class VectorRoleCompatibility:
    roles: frozenset[str]
    compatible_roles: frozenset[str]


def _compatibility_key(profile: dict[str, Any]) -> str:
    canonical = {
        "role": str(profile["role"]),
        "model": normalize_embedding_model_name(profile["model"]),
        "dimensions": int(profile["dimensions"]),
        "dtype": str(profile["dtype"]),
        "normalized": bool(profile["normalized"]),
        "recipe_id": profile["recipe_id"],
        "recipe": profile["recipe"],
        "input_hash_algorithm": profile["input_hash_algorithm"],
    }
    return vector_profile_fingerprint(canonical)


def _profile_matches_local(
    profile: Any,
    *,
    local_identity: dict[str, Any] | None,
    embedding_client: Any,
) -> bool:
    if not isinstance(profile, dict) or profile.get("reuse_policy", "compatible") != "compatible":
        return False
    if not profile.get("fingerprint"):
        return False
    try:
        role = str(profile["role"])
        profile_dimensions = int(profile["dimensions"])
        if local_identity is not None:
            local_dimensions = int(local_identity.get("dimensions") or 0)
            local_profile = vector_profile_from_identity(role, local_identity, local_dimensions)
        else:
            local_dimensions = int(getattr(embedding_client, "dimensions", 0) or 0)
            local_profile = vector_profile(role, embedding_client, local_dimensions)
        if profile_dimensions != local_dimensions:
            return False
        if local_profile.get("reuse_policy", "compatible") != "compatible" or not local_profile.get("fingerprint"):
            return False
        return (
            vector_identities_compatible(profile, local_profile)
            and _compatibility_key(profile) == _compatibility_key(local_profile)
        )
    except (KeyError, TypeError, ValueError):
        return False


def assess_vector_profiles(
    profiles: Any,
    *,
    local_identity: dict[str, Any] | None,
    embedding_client: Any = None,
) -> VectorRoleCompatibility:
    if not isinstance(profiles, list):
        return VectorRoleCompatibility(frozenset(), frozenset())
    roles = {
        role
        for profile in profiles
        if isinstance(profile, dict)
        and isinstance((role := profile.get("role")), str)
        and role in ROLE_TARGETS
    }
    compatible_roles = {
        str(profile["role"])
        for profile in profiles
        if _profile_matches_local(
            profile,
            local_identity=local_identity,
            embedding_client=embedding_client,
        )
    }
    return VectorRoleCompatibility(frozenset(roles), frozenset(compatible_roles))


def _read_vector_profiles(package: Any) -> list[Any]:
    try:
        profiles_document = json.loads(package.read_payload("vectors/profiles.json"))
        profiles = profiles_document["profiles"]
    except (KeyError, TypeError, ValueError):
        return []
    return profiles if isinstance(profiles, list) else []


def inspect_vector_reuse_counts(
    package_path: str | Path,
    *,
    local_identity: dict[str, Any] | None,
) -> dict[str, int]:
    """Count verified rows in an already validated package, including partial profiles."""
    from sag_api.sag.octx_importer import build_structured_plan

    with open_octx(package_path, validate=False) as package:
        profiles = _read_vector_profiles(package)
        compatible = assess_vector_profiles(profiles, local_identity=local_identity).compatible_roles
        if not compatible:
            return {}
        # The final installation namespace is chosen after confirmation. Keep this
        # read-only inspection independent of the resumable importer's plan.
        counts: dict[str, int] = {}
        with tempfile.TemporaryDirectory(dir=Path(package_path).parent) as staging:
            plan = Path(staging) / "preview.sqlite3"
            build_structured_plan(package_path, plan, str(uuid.uuid4()), validate=False)
            with closing(sqlite3.connect(plan)) as connection:
                for profile in profiles:
                    role = profile["role"]
                    if role not in compatible:
                        continue
                    try:
                        counts[role] = sum(
                            1 for batch in package.iter_vector_batches(ROLE_TARGETS[role])
                            for _ in _verified_rows(connection, role, profile, batch, local_identity=local_identity)
                        )
                    except ValueError:
                        # _index_role rejects the entire role on a binding mismatch.
                        counts[role] = 0
        return counts


def prepare_vector_reuse(
    package_path: str | Path,
    plan_path: str | Path,
    embedding_client: Any,
    *,
    prevalidated_vector_valid: bool | None = None,
    local_identity: dict[str, Any] | None = None,
) -> set[str]:
    """决定包内哪些向量角色可以直接复用。

    ``local_identity`` 是**当前配置**解析出的 embedding 身份（见
    ``octx_vector_protocol.configured_embedding_identity``）。生产路径必须传入：
    ``engine.resources.embedding`` 是 ``LimitedEmbeddingAdapter``，不代理
    ``dimensions``，仅凭 ``embedding_client`` 取属性会静默拿到 0 / None，
    从而永远禁用复用且不报错。省略时保留旧的运行时对象取值路径。
    """
    if prevalidated_vector_valid is False:
        return set()
    if prevalidated_vector_valid is None:
        report = validate_octx(package_path)
        vector_layer = report.capabilities.get("vectors")
        if vector_layer is None or vector_layer.version != "0.1" or vector_layer.valid is not True:
            return set()

    reusable: set[str] = set()
    plan = Path(plan_path)
    reuse_root = plan.parent / "vector-reuse"
    with open_octx(package_path, validate=False) as package, closing(sqlite3.connect(plan)) as connection:
        declaration = package.manifest.get("capabilities", {}).get("vectors")
        version = declaration.get("version") if isinstance(declaration, dict) else declaration
        if version != "0.1":
            return set()
        _create_cache(connection)
        connection.execute("DELETE FROM vector_reuse_locations")
        connection.execute("DELETE FROM vector_reuse_sources")
        profiles = _read_vector_profiles(package)
        compatibility = assess_vector_profiles(
            profiles,
            local_identity=local_identity,
            embedding_client=embedding_client,
        )
        for profile in profiles:
            role = str(profile.get("role") or "") if isinstance(profile, dict) else ""
            if role not in compatibility.compatible_roles:
                continue
            try:
                dimensions = int(profile["dimensions"])
                target = ROLE_TARGETS[role]
            except (KeyError, TypeError, ValueError):
                continue
            logical_path = f"vectors/{target}.arrow"
            output_path = reuse_root / f"{target}.arrow"
            try:
                _extract_payload(package, logical_path, output_path)
                role_valid = _index_role(
                    connection,
                    role=role,
                    profile=dict(profile),
                    arrow_path=output_path,
                    local_identity=local_identity or embedding_identity(embedding_client),
                )
            except (KeyError, OSError, ValueError):
                role_valid = False
            if not role_valid:
                connection.execute("DELETE FROM vector_reuse_locations WHERE role = ?", (role,))
                output_path.unlink(missing_ok=True)
                continue
            try:
                connection.execute(
                    """
                    INSERT INTO vector_reuse_sources(role, fingerprint, arrow_path, dimension)
                    VALUES (?, ?, ?, ?)
                    """,
                    (role, profile["fingerprint"], str(output_path), dimensions),
                )
            except sqlite3.IntegrityError:
                # Duplicate role declarations in a malformed package: skip the
                # role instead of failing the whole reuse preparation.
                connection.execute("DELETE FROM vector_reuse_locations WHERE role = ?", (role,))
                output_path.unlink(missing_ok=True)
                continue
            reusable.add(role)
        connection.commit()
    return reusable


class ArrowVectorReuseReader:
    """Batch reader for validated OCTX vectors backed by memory-mapped Arrow files."""

    def __init__(self, plan_path: str | Path) -> None:
        self._plan_path = Path(plan_path)
        self.rows_read = 0
        with closing(sqlite3.connect(self._plan_path)) as connection:
            _create_cache(connection)

    def __enter__(self) -> ArrowVectorReuseReader:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def get_many(
        self, role: str, record_ids: Sequence[str], *, texts: Sequence[str] | None = None,
    ) -> dict[str, list[float]]:
        if not record_ids:
            return {}
        locations: list[tuple[str, int, int]] = []
        with closing(sqlite3.connect(self._plan_path)) as connection:
            source_row = connection.execute(
                "SELECT arrow_path FROM vector_reuse_sources WHERE role = ?", (role,)
            ).fetchone()
            if source_row is None:
                return {}
            arrow_path = str(source_row[0])
            # The plan validates the archive. Check again against the actual
            # stored text after import, e.g. a title shortened by the database.
            expected = None if texts is None else {
                key: input_sha256(text) for key, text in zip(record_ids, texts, strict=True)
            }
            for offset in range(0, len(record_ids), 900):
                part = list(record_ids[offset : offset + 900])
                placeholders = ",".join("?" for _ in part)
                locations.extend(
                    (str(record_id), int(batch_index), int(row_index))
                    for record_id, batch_index, row_index, digest in connection.execute(
                        f"""
                        SELECT record_id, batch_index, row_index, input_sha256
                        FROM vector_reuse_locations
                        WHERE role = ? AND record_id IN ({placeholders})
                        """,  # noqa: S608
                        (role, *part),
                    )
                    if expected is None or digest == expected[record_id]
                )
        grouped: dict[int, list[tuple[str, int]]] = {}
        for record_id, batch_index, row_index in locations:
            grouped.setdefault(batch_index, []).append((record_id, row_index))
        vectors: dict[str, list[float]] = {}
        import pyarrow as pa
        import pyarrow.ipc as ipc

        with pa.memory_map(arrow_path, "r") as source:
            reader = ipc.open_file(source)
            for batch_index, rows in grouped.items():
                batch = reader.get_batch(batch_index)
                vector_column = batch.column(batch.schema.get_field_index("vector"))
                # _index_role validated fixed-size float32 vectors. View the mapped
                # batch once, then materialize only the rows requested by this page.
                values = vector_column.flatten().to_numpy(zero_copy_only=True)
                matrix = values.reshape(len(vector_column), vector_column.type.list_size)
                for record_id, row_index in rows:
                    vectors[record_id] = matrix[row_index].tolist()
        self.rows_read += len(vectors)
        return vectors

    def close(self) -> None:
        return


def get_reused_vector(plan_path: str | Path, role: str, record_id: str) -> list[float] | None:
    with ArrowVectorReuseReader(plan_path) as reader:
        return reader.get_many(role, [record_id]).get(record_id)


def reusable_roles(plan_path: str | Path) -> set[str]:
    with closing(sqlite3.connect(plan_path)) as connection:
        _create_cache(connection)
        rows = connection.execute("SELECT role FROM vector_reuse_sources")
        return {str(row[0]) for row in rows}

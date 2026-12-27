from __future__ import annotations

from unittest.mock import Mock
from urllib.parse import quote
from uuid import uuid4

import pytest

from sag_api.sag import image_index_store as store

_SOURCE = "source's id"
_DOCUMENT = "document's id"
_PUBLICATION = "revision/+一"
_SCOPE = (_SOURCE, _DOCUMENT, _PUBLICATION)


def _row(path="a.png", publication=_PUBLICATION, **overrides):
    query = f"?publication={quote(publication, safe='')}" if publication else ""
    return {
        "id": f"{_DOCUMENT}:{path}",
        "source_id": _SOURCE,
        "document_id": _DOCUMENT,
        "assets_dir": "book.assets",
        "image_path": path,
        "image_url": f"/images/{path}{query}",
        "vector": [1.0, 0.0],
        "input_fingerprint": "abc",
        **overrides,
    }


def test_probe_and_empty_merges_do_not_create_storage(tmp_path):
    root = tmp_path / "engine"
    generation = str(uuid4())
    index = store.image_index(data_dir=str(root), generation=generation)
    assert index.reusable_fingerprints(_SCOPE, 2) == {}
    index.merge(_SCOPE, 2, [])
    index.merge(_SCOPE, 2, [], replace=True)
    assert not root.exists()
    directory = store._lancedb_dir(str(root), generation)
    directory.mkdir(parents=True)
    assert index.reusable_fingerprints(_SCOPE, 2) == {}
    assert not index.verify(_SCOPE, 2, {})
    assert not list(directory.iterdir())
    (directory / f"{store.IMAGE_TABLE_NAME}.lance").mkdir()
    assert index.reusable_fingerprints(_SCOPE, 2) == {}
    assert not (directory / "__manifest").exists()


def test_invalid_image_table_is_not_reported_as_a_width_change(tmp_path):
    import pyarrow as pa

    schema = store.image_table_schema(2)
    field = schema.get_field_index("vector")
    for broken in (schema.remove(field), schema.set(field, pa.field("vector", pa.list_(pa.float64(), 3)))):
        with pytest.raises(store.ImageIndexSchemaMismatch) as failure:
            store.image_table_dimensions(broken)
        assert not isinstance(failure.value, store.ImageIndexDimensionMismatch)

    root = str(tmp_path)
    store._open_lancedb(root).create_table(store.IMAGE_TABLE_NAME, schema=schema)
    with pytest.raises(store.ImageIndexDimensionMismatch) as failure:
        store.image_index(data_dir=root).merge(_SCOPE, 3, [_row(vector=[1, 0, 0])])
    assert (failure.value.actual, failure.value.expected) == (2, 3)


def test_obsolete_input_deletion_matches_exact_revision_key_and_old_fingerprint(tmp_path):
    index = store.image_index(data_dir=str(tmp_path))
    table = store._open_lancedb(str(tmp_path)).create_table(store.IMAGE_TABLE_NAME, schema=store.image_table_schema(2))
    retained = [
        _row("b.png"), _row("new.png", input_fingerprint="new"),
        _row("a'1.png", publication="parked"), _row("a'1.png", assets_dir="other.assets"),
        _row("a'1.png", source_id="other"), _row("a'1.png", document_id="other"),
    ]
    table.add([_row("a'1.png"), *retained])
    index.delete_obsolete(_SCOPE, {
        ("book.assets", "a'1.png"): "abc", ("book.assets", "new.png"): "old",
    })
    rows = store._open_image_table(str(tmp_path)).to_arrow().to_pylist()
    fields = ("source_id", "document_id", "assets_dir", "image_url", "input_fingerprint")
    assert sorted(tuple(row[k] for k in fields) for row in rows) == sorted(
        tuple(row[k] for k in fields) for row in retained
    )


def test_legacy_migration_only_on_write_preserves_existing_vectors(tmp_path):
    root = str(tmp_path)
    index = store.image_index(data_dir=root)
    db = store._open_lancedb(root)
    assert index.reusable_fingerprints(_SCOPE, 2) == {}
    assert not db.list_tables().tables
    schema = store.image_table_schema(2)
    legacy = schema.remove(schema.get_field_index("input_fingerprint"))
    table = db.create_table(store.IMAGE_TABLE_NAME, schema=legacy)
    table.add([{k: v for k, v in _row(path).items() if k != "input_fingerprint"} for path in ("a.png", "b.png")])
    assert index.reusable_fingerprints(_SCOPE, 2) == {}
    with pytest.raises(ValueError, match="维度"):
        index.merge(_SCOPE, 3, [_row(vector=[1, 0, 0])])
    assert db.open_table(store.IMAGE_TABLE_NAME).schema == legacy

    index.merge(_SCOPE, 2, [_row(vector=[0, 1])])
    table = db.open_table(store.IMAGE_TABLE_NAME)
    assert table.schema == schema
    assert table.count_rows() == 2
    rows = {row["image_path"]: row for row in table.search().to_list()}
    assert rows["a.png"]["vector"] == [0, 1]
    assert rows["b.png"]["vector"] == [1, 0]
    assert rows["b.png"]["input_fingerprint"] is None
    assert index.reusable_fingerprints(_SCOPE, 2) == {("book.assets", "a.png"): "abc"}


def test_reuse_excludes_duplicates_invalid_vectors_and_other_publications(tmp_path):
    root = str(tmp_path)
    index = store.image_index(data_dir=root)
    table = store._open_lancedb(root).create_table(store.IMAGE_TABLE_NAME, schema=store.image_table_schema(2))
    table.add([
        _row("duplicate.png"),
        *[_row(f"{i}.png") for i in range(130)],
        _row("duplicate.png", input_fingerprint=None),
        _row("null.png", vector=None),
        _row("infinite.png", vector=[float("inf"), 1]),
        _row("partial.png", vector=[1, None]),
        _row("zero.png", vector=[0, 0]),
        _row("empty.png", input_fingerprint=" "),
        _row("1.png", publication="other"),
        _row("unpublished.png", publication=None),
    ])
    expected = {("book.assets", f"{i}.png"): "abc" for i in range(130)}
    assert index.reusable_fingerprints(_SCOPE, 2) == expected
    assets = {("book.assets", name): "abc" for name in ("duplicate.png", "zero.png", "1.png", "2.png", "3.png")}
    urls = {key: _row(key[1])["image_url"] for key in assets}
    urls["book.assets", "2.png"] = "wrong-url"
    assets["book.assets", "3.png"] = "stale"
    assert index.exportable_vectors(_SCOPE, 2, assets, urls) == {("book.assets", "1.png"): [1, 0]}
    with pytest.raises(store.ImageIndexDimensionMismatch) as error:
        index.reusable_fingerprints(_SCOPE, 3)
    assert (error.value.actual, error.value.expected) == (2, 3)
    assert index.reusable_fingerprints((_SOURCE, _DOCUMENT, None), 2) == {("book.assets", "unpublished.png"): "abc"}
    index.verify(_SCOPE, 2, expected)
    with pytest.raises(RuntimeError, match="校验"):
        index.verify(_SCOPE, 2, {("book.assets", "duplicate.png"): "abc"})


def test_batch_read_checks_exact_pairs_links_and_duplicates_before_scoped_cleanup(tmp_path):
    index = store.image_index(data_dir=str(tmp_path))
    expected = {("book.assets", "a's.png"): "abc", ("other's.assets", "b.png"): "abc"}
    rows = [_row(path, assets_dir=directory) for directory, path in expected]
    urls = {key: row["image_url"] for key, row in zip(expected, rows, strict=True)}
    index.merge(_SCOPE, 2, rows)
    table = store._open_image_table(str(tmp_path))
    # The crossed pair even shares a retained URL. Neither the batch nor cleanup may match it by URL alone.
    table.add([_row("b.png"), _row("b.png", publication="parked"), _row("b.png", document_id="other")])
    assert not index.verify(_SCOPE, 2, expected, batch=True, expected_urls=urls)
    assert index.verify(_SCOPE, 2, expected, expected_urls=urls)
    with pytest.raises(RuntimeError, match="校验"):
        index.verify(_SCOPE, 2, expected, batch=True, expected_urls={})
    index.delete_stale(_SCOPE, expected)
    table = store._open_image_table(str(tmp_path))
    assert table.count_rows() == 4
    assert not index.verify(_SCOPE, 2, expected, expected_urls=urls)
    table.add([rows[0]])
    with pytest.raises(RuntimeError, match="校验"):
        index.verify(_SCOPE, 2, expected, batch=True)
    assert index.verify(_SCOPE, 2, {})
    index.delete_stale(_SCOPE, {})
    assert not index.verify(_SCOPE, 2, {})
    assert store._open_image_table(str(tmp_path)).count_rows() == 2


def test_patch_and_full_replace_respect_document_source_and_generation(tmp_path):
    root = str(tmp_path)
    index = store.image_index(data_dir=root)
    generation = str(uuid4())
    store.image_index(data_dir=root, generation=generation).merge(_SCOPE, 2, [_row()], replace=True)
    table = store._open_lancedb(root).create_table(store.IMAGE_TABLE_NAME, schema=store.image_table_schema(2))
    table.add([
        _row(publication="older"),
        _row("stale.png"),
        _row(document_id="parked"),
        _row(source_id="other"),
    ])
    for _ in range(2):
        index.merge(_SCOPE, 2, [_row()])
    index.merge(_SCOPE, 2, [])
    assert store._open_image_table(root).count_rows() == 5
    index.verify(_SCOPE, 2, {("book.assets", "a.png"): "abc"})
    version = store._open_image_table(root).version
    index.merge(_SCOPE, 2, [_row(input_fingerprint="updated"), _row("b.png")], replace=True)
    table = store._open_image_table(root)
    assert table.version == version + 1
    assert table.count_rows() == 5
    assert index.reusable_fingerprints(_SCOPE, 2) == {
        ("book.assets", "a.png"): "updated", ("book.assets", "b.png"): "abc",
    }
    with pytest.raises(RuntimeError, match="校验"):
        index.verify(_SCOPE, 2, {("book.assets", "a.png"): "abc"})
    index.merge(_SCOPE, 2, [], replace=True)
    remaining = store._open_image_table(root).search().select(["source_id", "document_id", "image_url"]).to_list()
    assert {(r["source_id"], r["document_id"], r["image_url"]) for r in remaining} == {
        (_SOURCE, "parked", _row()["image_url"]),
        ("other", _DOCUMENT, _row()["image_url"]),
        (_SOURCE, _DOCUMENT, _row(publication="older")["image_url"]),
    }
    assert store._open_image_table(root, generation).count_rows() == 1


def test_sync_keeps_verified_rows_and_removes_only_stale_assets(tmp_path):
    root = str(tmp_path)
    index = store.image_index(data_dir=root)
    keep = {("book.assets", "a.png"): "abc"}
    index.merge(_SCOPE, 2, [_row(), _row("stale.png")], replace=True)
    table = store._open_image_table(root)
    table.add([_row(publication="old")])
    before = table.version
    with pytest.raises(RuntimeError, match="已变化"):
        index.merge(_SCOPE, 2, [], replace=True, keep={("book.assets", "a.png"): "wrong"})
    assert store._open_image_table(root).version == before

    index.merge(_SCOPE, 2, [_row("b.png")], replace=True, keep=keep)
    assert store._open_image_table(root).version == before + 1
    assert index.reusable_fingerprints(_SCOPE, 2) == keep | {("book.assets", "b.png"): "abc"}
    index.merge(_SCOPE, 2, [], replace=True, keep=keep)
    assert index.reusable_fingerprints(_SCOPE, 2) == keep
    assert store._open_image_table(root).count_rows() == 2
    version = store._open_image_table(root).version
    index.merge(_SCOPE, 2, [], replace=True, keep=keep)
    assert store._open_image_table(root).version == version


def test_bad_input_cannot_clear_document_and_read_errors_are_safe(tmp_path, monkeypatch):
    index = store.image_index(data_dir=str(tmp_path))
    index.merge(_SCOPE, 2, [_row()], replace=True)
    for invalid in ([_row(), _row()], [_row(publication="old")], [_row(vector=[1e-90, 0])]):
        with pytest.raises(ValueError):
            index.merge(_SCOPE, 2, invalid, replace=True)
    assert index.reusable_fingerprints(_SCOPE, 2) == {("book.assets", "a.png"): "abc"}

    def broken_table(*args):
        raise OSError("sensitive path")

    monkeypatch.setattr(index.store, "open_table", broken_table)
    with pytest.raises(RuntimeError, match="读取失败") as exc:
        index.verify(_SCOPE, 2, {("book.assets", "a.png"): "abc"})
    assert "sensitive" not in str(exc.value)


@pytest.mark.parametrize("provider", ["es", "oceanbase"])
def test_server_images_follow_generation_and_never_use_local_files(tmp_path, monkeypatch, provider):
    from sag_api.core.config import Settings

    active, parked = uuid4().hex, uuid4().hex
    config = Settings(
        _env_file=None, data_dir=str(tmp_path), sag_vector_provider=provider, active_vector_generation=active,
        sag_es_hosts=["https://es.example:9243"], sag_oceanbase_vector_database="owned_vectors",
    )
    base = store.image_index(config, generation=None)
    current = store.image_index(config)
    if provider == "es":
        assert base.store.config.hosts == ["https://es.example:9243"]
        assert base.store.index == "document_images"
        assert current.store.index == f"{store.generation_name(active)}-document_images"
    else:
        assert base.store.config.database == "owned_vectors"
        assert current.store.config.database == store.generation_name(active)
        monkeypatch.setattr(store.ImageIndex, "database_exists", lambda self, name: name == "existing")
        assert not store.generation_exists(config, parked)

    names = [store.generation_name(active), store.generation_name(parked), "other", "aim_vectors_bad"]
    monkeypatch.setattr(store.ImageIndex, "generation_names", lambda self: names)
    indexes = list(store.deletion_indexes(config, str(tmp_path), None, all_generations=True))
    assert len(indexes) == 3 and all(type(index.store) is type(base.store) for index in indexes)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("provider", ["lancedb", "pgvector", "es", "oceanbase"])
def test_single_generation_deletion_uses_the_same_destination_as_reads(tmp_path, monkeypatch, provider):
    from sag_api.core.config import Settings
    from sag_api.sag.image_vectors import delete_by_document, delete_by_documents, delete_by_source

    config = Settings(
        _env_file=None, data_dir=str(tmp_path), sag_vector_provider=provider, active_vector_generation=uuid4().hex,
    )
    opened = Mock()
    monkeypatch.setattr(store.ImageIndex, "open", opened)
    for selection in ({}, {"generation": None}, {"generation": uuid4().hex}):
        store.image_index(config, **selection)
        expected = opened.call_args
        for delete, target in (
            (delete_by_document, _DOCUMENT), (delete_by_documents, [_DOCUMENT]), (delete_by_source, _SOURCE),
        ):
            opened.reset_mock()
            delete(str(tmp_path), target, settings=config, strict=True, all_generations=False, **selection)
            assert opened.call_args_list == [expected]


def test_postgres_generation_registration_keeps_the_original_owner(tmp_path, monkeypatch):
    from sag_api.core.config import Settings

    active = uuid4().hex
    config = Settings(
        _env_file=None, data_dir=str(tmp_path), sag_vector_provider="pgvector",
        sag_pg_database="original", active_vector_generation=active,
    )
    open_index = Mock()
    open_index.return_value.register_generation.return_value = False
    monkeypatch.setattr(store.ImageIndex, "open", open_index)
    with pytest.raises(store.DatabaseError, match="目标库不存在"):
        store.register_image_generation(config, active)
    assert open_index.call_args.args[0].connection.database == "original"
    open_index.return_value.register_generation.assert_called_once_with(store.generation_name(active))

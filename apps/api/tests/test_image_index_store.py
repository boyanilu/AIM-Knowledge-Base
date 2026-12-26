from __future__ import annotations

from urllib.parse import quote
from uuid import uuid4

import pytest

from sag_api.sag import image_index_store as store

_SOURCE = "source's id"
_DOCUMENT = "document's id"
_PUBLICATION = "revision/+一"
_SCOPE = (None, _SOURCE, _DOCUMENT, _PUBLICATION, 2)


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
    scope = (str(root), str(uuid4()), *_SCOPE[1:])
    assert store.reusable_fingerprints(*scope) == {}
    store.merge_image_rows(*scope, [], replace=False)
    store.merge_image_rows(*scope, [], replace=True)
    assert not root.exists()
    directory = store._lancedb_dir(*scope[:2])
    directory.mkdir(parents=True)
    assert store.reusable_fingerprints(*scope) == {}
    assert not store.verify_image_rows(*scope, {})
    assert not list(directory.iterdir())
    (directory / f"{store.IMAGE_TABLE_NAME}.lance").mkdir()
    assert store.reusable_fingerprints(*scope) == {}
    assert not (directory / "__manifest").exists()


def test_invalid_image_table_is_not_reported_as_a_width_change(tmp_path):
    import pyarrow as pa

    schema = store.image_table_schema(2)
    index = schema.get_field_index("vector")
    for broken in (schema.remove(index), schema.set(index, pa.field("vector", pa.list_(pa.float64(), 3)))):
        with pytest.raises(store.ImageIndexSchemaMismatch) as failure:
            store.image_table_dimensions(broken)
        assert not isinstance(failure.value, store.ImageIndexDimensionMismatch)

    root = str(tmp_path)
    store._open_lancedb(root).create_table(store.IMAGE_TABLE_NAME, schema=schema)
    with pytest.raises(store.ImageIndexDimensionMismatch) as failure:
        store._writable_table(root, None, store.image_table_schema(3))
    assert (failure.value.actual, failure.value.expected) == (2, 3)


def test_obsolete_input_deletion_matches_exact_revision_key_and_old_fingerprint(tmp_path):
    scope = (str(tmp_path), *_SCOPE)
    table = store._open_lancedb(str(tmp_path)).create_table(store.IMAGE_TABLE_NAME, schema=store.image_table_schema(2))
    retained = [
        _row("b.png"), _row("new.png", input_fingerprint="new"),
        _row("a'1.png", publication="parked"), _row("a'1.png", assets_dir="other.assets"),
        _row("a'1.png", source_id="other"), _row("a'1.png", document_id="other"),
    ]
    table.add([_row("a'1.png"), *retained])
    store.delete_obsolete_image_rows(*scope[:-1], {
        ("book.assets", "a'1.png"): "abc", ("book.assets", "new.png"): "old",
    })
    rows = store._open_image_table(str(tmp_path)).to_arrow().to_pylist()
    fields = ("source_id", "document_id", "assets_dir", "image_url", "input_fingerprint")
    assert sorted(tuple(row[k] for k in fields) for row in rows) == sorted(
        tuple(row[k] for k in fields) for row in retained
    )


def test_legacy_migration_only_on_write_preserves_existing_vectors(tmp_path):
    root = str(tmp_path)
    scope = (root, *_SCOPE)
    db = store._open_lancedb(root)
    assert store.reusable_fingerprints(*scope) == {}
    assert not store._table_names(db)
    schema = store.image_table_schema(2)
    legacy = schema.remove(schema.get_field_index("input_fingerprint"))
    table = db.create_table(store.IMAGE_TABLE_NAME, schema=legacy)
    table.add([{k: v for k, v in _row(path).items() if k != "input_fingerprint"} for path in ("a.png", "b.png")])
    assert store.reusable_fingerprints(*scope) == {}
    with pytest.raises(ValueError, match="维度"):
        store.merge_image_rows(*scope[:-1], 3, [_row(vector=[1, 0, 0])], replace=False)
    assert db.open_table(store.IMAGE_TABLE_NAME).schema == legacy

    store.merge_image_rows(*scope, [_row(vector=[0, 1])], replace=False)
    table = db.open_table(store.IMAGE_TABLE_NAME)
    assert table.schema == schema
    assert table.count_rows() == 2
    rows = {row["image_path"]: row for row in table.search().to_list()}
    assert rows["a.png"]["vector"] == [0, 1]
    assert rows["b.png"]["vector"] == [1, 0]
    assert rows["b.png"]["input_fingerprint"] is None
    assert store.reusable_fingerprints(*scope) == {("book.assets", "a.png"): "abc"}


def test_reuse_excludes_duplicates_invalid_vectors_and_other_publications(tmp_path):
    root = str(tmp_path)
    scope = (root, *_SCOPE)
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
    assert store.reusable_fingerprints(*scope) == expected
    assets = {("book.assets", name): "abc" for name in ("duplicate.png", "zero.png", "1.png", "2.png", "3.png")}
    urls = {key: _row(key[1])["image_url"] for key in assets}
    urls["book.assets", "2.png"] = "wrong-url"
    assets["book.assets", "3.png"] = "stale"
    assert store.exportable_vectors(table, *_SCOPE[1:], assets, urls) == {("book.assets", "1.png"): [1, 0]}
    with pytest.raises(store.ImageIndexDimensionMismatch) as error:
        store.reusable_fingerprints(*scope[:-1], 3)
    assert (error.value.actual, error.value.expected) == (2, 3)
    assert store.reusable_fingerprints(*scope[:-2], None, 2) == {("book.assets", "unpublished.png"): "abc"}
    store.verify_image_rows(*scope, expected)
    with pytest.raises(RuntimeError, match="校验"):
        store.verify_image_rows(*scope, {("book.assets", "duplicate.png"): "abc"})


def test_batch_read_checks_exact_pairs_links_and_duplicates_before_scoped_cleanup(tmp_path):
    scope = (str(tmp_path), *_SCOPE)
    expected = {("book.assets", "a's.png"): "abc", ("other's.assets", "b.png"): "abc"}
    rows = [_row(path, assets_dir=directory) for directory, path in expected]
    urls = {key: row["image_url"] for key, row in zip(expected, rows, strict=True)}
    table = store.merge_image_rows(*scope, rows, replace=False)
    # The crossed pair even shares a retained URL. Neither the batch nor cleanup may match it by URL alone.
    table.add([_row("b.png"), _row("b.png", publication="parked"), _row("b.png", document_id="other")])
    assert not store.verify_image_rows(*scope, expected, batch_table=table, expected_urls=urls)
    assert store.verify_image_rows(*scope, expected, expected_urls=urls)
    with pytest.raises(RuntimeError, match="校验"):
        store.verify_image_rows(*scope, expected, batch_table=table, expected_urls={})
    store.delete_stale_image_rows(*scope[:-1], expected)
    table = store._open_image_table(str(tmp_path))
    assert table.count_rows() == 4
    assert not store.verify_image_rows(*scope, expected, expected_urls=urls)
    table.add([rows[0]])
    with pytest.raises(RuntimeError, match="校验"):
        store.verify_image_rows(*scope, expected, batch_table=table)
    assert store.verify_image_rows(*scope, {})
    store.delete_stale_image_rows(*scope[:-1], {})
    assert not store.verify_image_rows(*scope, {})
    assert store._open_image_table(str(tmp_path)).count_rows() == 2


def test_patch_and_full_replace_respect_document_source_and_generation(tmp_path):
    root = str(tmp_path)
    scope = (root, *_SCOPE)
    generation = str(uuid4())
    store.merge_image_rows(root, generation, *_SCOPE[1:], [_row()], replace=True)
    table = store._open_lancedb(root).create_table(store.IMAGE_TABLE_NAME, schema=store.image_table_schema(2))
    table.add([
        _row(publication="older"),
        _row("stale.png"),
        _row(document_id="parked"),
        _row(source_id="other"),
    ])
    for _ in range(2):
        store.merge_image_rows(*scope, [_row()], replace=False)
    store.merge_image_rows(*scope, [], replace=False)
    assert store._open_image_table(root).count_rows() == 5
    store.verify_image_rows(*scope, {("book.assets", "a.png"): "abc"})
    version = store._open_image_table(root).version
    store.merge_image_rows(*scope, [_row(input_fingerprint="updated"), _row("b.png")], replace=True)
    table = store._open_image_table(root)
    assert table.version == version + 1
    assert table.count_rows() == 5
    assert store.reusable_fingerprints(*scope) == {("book.assets", "a.png"): "updated", ("book.assets", "b.png"): "abc"}
    with pytest.raises(RuntimeError, match="校验"):
        store.verify_image_rows(*scope, {("book.assets", "a.png"): "abc"})
    store.merge_image_rows(*scope, [], replace=True)
    remaining = store._open_image_table(root).search().select(["source_id", "document_id", "image_url"]).to_list()
    assert {(r["source_id"], r["document_id"], r["image_url"]) for r in remaining} == {
        (_SOURCE, "parked", _row()["image_url"]),
        ("other", _DOCUMENT, _row()["image_url"]),
        (_SOURCE, _DOCUMENT, _row(publication="older")["image_url"]),
    }
    assert store._open_image_table(root, generation).count_rows() == 1


def test_sync_keeps_verified_rows_and_removes_only_stale_assets(tmp_path):
    root = str(tmp_path)
    scope = (root, *_SCOPE)
    keep = {("book.assets", "a.png"): "abc"}
    store.merge_image_rows(*scope, [_row(), _row("stale.png")], replace=True)
    table = store._open_image_table(root)
    table.add([_row(publication="old")])
    before = table.version
    with pytest.raises(RuntimeError, match="已变化"):
        store.merge_image_rows(*scope, [], replace=True, keep={("book.assets", "a.png"): "wrong"})
    assert store._open_image_table(root).version == before

    store.merge_image_rows(*scope, [_row("b.png")], replace=True, keep=keep)
    assert store._open_image_table(root).version == before + 1
    assert store.reusable_fingerprints(*scope) == keep | {("book.assets", "b.png"): "abc"}
    store.merge_image_rows(*scope, [], replace=True, keep=keep)
    assert store.reusable_fingerprints(*scope) == keep
    assert store._open_image_table(root).count_rows() == 2
    version = store._open_image_table(root).version
    store.merge_image_rows(*scope, [], replace=True, keep=keep)
    assert store._open_image_table(root).version == version


def test_bad_input_cannot_clear_document_and_read_errors_are_safe(tmp_path, monkeypatch):
    scope = (str(tmp_path), *_SCOPE)
    store.merge_image_rows(*scope, [_row()], replace=True)
    for invalid in ([_row(), _row()], [_row(publication="old")], [_row(vector=[1e-90, 0])]):
        with pytest.raises(ValueError):
            store.merge_image_rows(*scope, invalid, replace=True)
    assert store.reusable_fingerprints(*scope) == {("book.assets", "a.png"): "abc"}

    def broken_table(*args):
        raise OSError("sensitive path")

    monkeypatch.setattr(store, "_open_image_table", broken_table)
    with pytest.raises(RuntimeError, match="读取失败") as exc:
        store.verify_image_rows(*scope, {("book.assets", "a.png"): "abc"})
    assert "sensitive" not in str(exc.value)

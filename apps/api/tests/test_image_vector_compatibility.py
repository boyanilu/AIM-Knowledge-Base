"""Portable identities use wire input, while the local identity still binds the endpoint."""

import hashlib
import json
import mimetypes
import os
import runpy

import pyarrow as pa
import pytest
from aimlab.sag.multimodal import fingerprints

from sag_api.core.config import Settings
from sag_api.core.errors import ValidationError
from sag_api.sag import bundle_image_vectors as bundle
from sag_api.sag import image_vectors as images
from sag_api.sag.image_candidates import DocumentImageCandidate, ImageScan
from sag_api.sag.image_vector_compatibility import build_image_vector_profile, profile_mismatch, valid_profile


def test_unregistered_extensions_keep_legacy_mime_fallbacks(monkeypatch):
    monkeypatch.setattr(mimetypes, "guess_type", lambda name: (None, None))
    legacy = fingerprints.legacy_image_mimes()
    assert legacy[".webp"] == "image/webp"
    assert legacy[".png"] == legacy[".jpg"] == "image/jpeg"


def test_denied_mime_registry_allows_startup_without_assuming_legacy_types(monkeypatch):
    def denied(name):
        raise PermissionError("Windows MIME registry is unavailable")

    monkeypatch.setattr(mimetypes, "guess_type", denied)
    # Execute the import-time snapshot without replacing the process-wide module.
    fingerprint = runpy.run_path(fingerprints.__file__)["local_fingerprint"]
    for suffix, mime in fingerprints.IMAGE_MIME_TYPES.items():
        recipe = json.dumps(["image.v2", "caption", "digest", mime])
        assert fingerprint("caption", "digest", "file" + suffix) == hashlib.sha256(recipe.encode()).hexdigest()


def test_same_input_across_gateways_and_token_limits(tmp_path, monkeypatch):
    source = Settings.model_construct(
        embedding_model="qwen3-vl-embedding", embedding_dimensions=2560, embedding_max_tokens=8192,
        embedding_base_url="https://llm-example.cn-beijing.maas.aliyuncs.com/api/v1",
    )
    target = source.model_copy(update={
        "embedding_base_url": "http://intranet.invalid:8080/tenant/api/v1", "embedding_max_tokens": 512,
        "embedding_dimensions": None, "embedding_schema_dimensions": 2560, "embedding_request_dimensions": 2560,
        "embedding_api_key": "a-different-key", "embedding_timeout": 5,
    })
    file = tmp_path / "one.JPG"
    file.write_bytes(b"first")
    image = DocumentImageCandidate("doc.assets", file.name, str(file), "/local/image", "中文图注", "Title")
    scan = ImageScan(candidates=[image])

    def identify(settings):
        adapter = images.build_multimodal_embedding_adapter(settings, prepare_only=True)
        portable = {}
        local = images.image_fingerprints(scan, adapter, portable=portable)
        assert local == images.image_fingerprints(scan, adapter)
        return local, build_image_vector_profile(adapter), portable

    monkeypatch.setitem(fingerprints.LEGACY_IMAGE_MIMES, ".jpg", "image/jpeg")
    local, profile, inputs = identify(source)
    monkeypatch.setitem(mimetypes.types_map, ".jpg", "image/pjpeg")
    assert images.image_file_to_data_uri(str(file)).startswith("data:image/jpeg;base64,")
    assert identify(source)[0] == local
    monkeypatch.setitem(fingerprints.LEGACY_IMAGE_MIMES, ".jpg", "image/pjpeg")
    corrected, _, corrected_inputs = identify(source)
    assert corrected != local and corrected_inputs == inputs
    other, target_profile, other_inputs = identify(target)
    assert other != local and other_inputs == inputs and target_profile == profile
    assert valid_profile(profile, 2560) and profile_mismatch(profile, target_profile) is None
    assert not valid_profile({**profile, "version": True}, 2560)
    assert not valid_profile({**profile, "request_dimensions": False}, 2560)
    assert profile_mismatch(profile, {**profile, "model": "different"}) == "model_mismatch"
    assert profile_mismatch(profile, {**profile, "formatter_version": "next"}) == "recipe_mismatch"
    versions = [
        identify(source.model_copy(update={"embedding_model": f"qwen3-vl-embedding:{version}"}))[1]
        for version in ("Prod", "prod")
    ]
    assert all(valid_profile(item, 2560) for item in versions)
    assert profile_mismatch(*versions) == "model_version_mismatch"
    assert versions[1]["version"] == 2 and profile_mismatch(versions[1], versions[1]) is None
    old = {**versions[1], "version": 1}
    assert valid_profile(old, 2560) and profile_mismatch(old, versions[1]) == "model_version_mismatch"
    file.write_bytes(b"second")
    assert identify(target)[2] != inputs


@pytest.mark.parametrize("portable", [True, False])
def test_cache_rechecks_same_named_images_in_different_documents(tmp_path, portable):
    # Documents parsed with the same settings can have identical relative image paths.
    key = ("parsed.0123456789abcdef.assets", "page.png")
    vectors = {"a": [1.0, 0.0], "b": [0.0, 1.0]}
    documents = [
        {"snapshot_document_id": doc, "original": {"parser_artifact": {
            "assets_path": f"assets/{doc}", "assets_filename": key[0],
        }}} for doc in vectors
    ]
    path = tmp_path / "image-vectors.arrow"
    info = {"version": 1, "dimensions": 2, "count": 2, "path": f"sources/{tmp_path.name}/{path.name}"}
    if portable:
        settings = Settings.model_construct(embedding_model="qwen3-vl-embedding", embedding_dimensions=2)
        adapter = images.build_multimodal_embedding_adapter(settings, prepare_only=True)
        info["portable"] = build_image_vector_profile(adapter)

    def write(order):
        schema = bundle._schema(2)
        with path.open("wb") as stream, pa.ipc.new_file(stream, schema) as writer:
            for doc in order:
                batch = pa.RecordBatch.from_pylist([{
                    "snapshot_document_id": doc, "assets_dir": key[0], "image_path": key[1],
                    "input_fingerprint": doc * 64, "vector": vectors[doc],
                }], schema=schema)
                metadata = None
                if portable:
                    inputs = doc.encode() * 32
                    metadata = {
                        bundle._INPUTS: inputs, bundle._BINDING: bundle._batch_binding(info["portable"], batch, inputs),
                    }
                writer.write_batch(batch, custom_metadata=metadata)

    write(vectors)
    cache = bundle.inspect_cache(tmp_path, {"image_vectors": info}, documents, allowed=True, max_rows=2)
    assert {doc: cache.load(doc)[key] for doc in vectors} == vectors
    # A reordered file can retain its size, timestamps and valid per-batch metadata.
    original = path.stat()
    write(reversed(vectors))
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert bundle.FileSignature.from_path(path) == cache.signature
    with pytest.raises(ValidationError, match="图片向量文件"):
        cache.load("a")

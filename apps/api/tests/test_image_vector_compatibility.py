"""Portable identities use wire input, while the local identity still binds the endpoint."""

import mimetypes

from sag_api.core.config import Settings
from sag_api.sag import image_vectors as images
from sag_api.sag.image_candidates import DocumentImageCandidate, ImageScan
from sag_api.sag.image_vector_compatibility import build_image_vector_profile, profile_mismatch, valid_profile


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

    local, profile, inputs = identify(source)
    monkeypatch.setitem(mimetypes.types_map, ".jpg", "image/pjpeg")
    assert images.image_file_to_data_uri(str(file)).startswith("data:image/jpeg;base64,")
    other, target_profile, other_inputs = identify(target)
    assert other != local and other_inputs == inputs and target_profile == profile
    assert valid_profile(profile, 2560) and profile_mismatch(profile, target_profile) is None
    assert not valid_profile({**profile, "version": True}, 2560)
    assert not valid_profile({**profile, "request_dimensions": False}, 2560)
    assert profile_mismatch(profile, {**profile, "model": "different"}) == "model_mismatch"
    assert profile_mismatch(profile, {**profile, "formatter_version": "next"}) == "recipe_mismatch"
    file.write_bytes(b"second")
    assert identify(target)[2] != inputs

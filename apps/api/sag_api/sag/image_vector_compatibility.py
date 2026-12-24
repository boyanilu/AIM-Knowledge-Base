"""Knowledge ZIP image identity. Local index and job identities remain stricter."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

from sag_api.sag.octx_vector_protocol import normalize_embedding_model_name

if TYPE_CHECKING:
    from sag_api.sag.embedding_adapters import DashScopeEmbeddingAdapter


def _image_model(model: str) -> str:
    # A gateway may route version labels by their exact wire spelling.
    base, separator, version = model.strip().rsplit("/", 1)[-1].partition(":")
    return normalize_embedding_model_name(base) + separator + version


def build_image_vector_profile(adapter: DashScopeEmbeddingAdapter) -> dict:
    """Only output semantics belong here. The adapter's full identity includes connection settings."""
    config = adapter.config
    model = _image_model(config.model)
    return {
        # Ordinary unversioned models retain compatibility with 0.0.7 readers.
        "version": 2 if ":" in model else 1,
        "model": model,
        "schema_dimensions": config.schema_dimensions,
        "request_dimensions": config.request_dimensions,
        "dtype": "float32",
        "recipe_id": "image.multimodal.v1",
        "formatter_version": adapter.reuse_identity().formatter_version,
        "input_hash_algorithm": "sha256",
    }


def valid_profile(profile: object, dimensions: int) -> bool:
    if not isinstance(profile, dict) or set(profile) != {
        "version", "model", "schema_dimensions", "request_dimensions",
        "dtype", "recipe_id", "formatter_version", "input_hash_algorithm",
    }:
        return False
    request = profile["request_dimensions"]
    return (
        type(profile["version"]) is int and profile["version"] in (1, 2)
        and type(profile["schema_dimensions"]) is int and profile["schema_dimensions"] == dimensions
        and (request is None or (type(request) is int and 0 < request <= 65536))
        and profile["dtype"] == "float32" and profile["input_hash_algorithm"] == "sha256"
        and all(isinstance(profile[key], str) and profile[key].strip() for key in (
            "model", "recipe_id", "formatter_version",
        ))
        and profile["model"] == _image_model(profile["model"])
    )


def profile_mismatch(source: dict, target: dict) -> str | None:
    # Model selection accepts versioned aliases. Reuse must preserve that suffix.
    if source["model"] != target["model"]:
        if source["model"].partition(":")[0] == target["model"].partition(":")[0]:
            return "model_version_mismatch"
        return "model_mismatch"
    if source["version"] == 1 and ":" in source["model"]:
        # A v1 exporter lowercased the suffix. Its original spelling is unknowable.
        return "model_version_mismatch"
    if source["schema_dimensions"] != target["schema_dimensions"]:
        return "schema_dimension_mismatch"
    if source["request_dimensions"] != target["request_dimensions"]:
        return "request_dimension_mismatch"
    return None if source == target else "recipe_mismatch"


def portable_image_fingerprint(image_sha256: str, mime: str, wire_text: str | None) -> bytes:
    """Hash the actual input, including the absence of a text field."""
    data = json.dumps(["image.input.v1", image_sha256, mime, wire_text], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).digest()

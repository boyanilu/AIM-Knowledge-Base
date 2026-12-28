"""Exercise the desktop spec with the locked LiteLLM data and tiktoken readers."""

import hashlib
from importlib.metadata import distribution
from pathlib import Path

import pytest
import tiktoken.load
from tiktoken_ext import openai_public

from tests.test_desktop_certificates import _evaluate_spec

TOKENIZERS = Path("litellm/litellm_core_utils/tokenizers")


def _cache_key(encoding):
    url = f"https://openaipublic.blob.core.windows.net/encodings/{encoding}.tiktoken"
    return hashlib.sha1(url.encode()).hexdigest()


@pytest.mark.parametrize("encoding", ["cl100k_base", "o200k_base", "p50k_base"])
def test_packaged_tokenizer_loads_without_downloading_or_mutating_wheel(monkeypatch, tmp_path, encoding):
    key = _cache_key(encoding)
    ranks = Path(distribution("litellm").locate_file(TOKENIZERS / key)).read_bytes()
    source = tmp_path / "wheel" / key
    source.parent.mkdir()
    original = ranks.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    source.write_bytes(original)
    other = ("anthropic_tokenizer.json", str(TOKENIZERS))
    data = [(str(source), str(TOKENIZERS)), other]
    spec = _evaluate_spec(monkeypatch, tmp_path, litellm_files=data)
    assert other in spec["datas"]
    [cached] = [Path(path) for path, folder in spec["datas"] if Path(folder) == TOKENIZERS and Path(path).name == key]

    def reject_download(*args, **kwargs):
        pytest.fail(f"tiktoken attempted to download {encoding}")

    monkeypatch.setattr(tiktoken.load, "read_file", reject_download)
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(cached.parent))
    # Use the actual constructor, independent of any in-process encoding cache.
    assert getattr(openai_public, encoding)()["mergeable_ranks"]
    assert source.read_bytes() == original


def test_desktop_build_rejects_corrupt_tokenizer(monkeypatch, tmp_path):
    source = tmp_path / _cache_key("cl100k_base")
    source.write_bytes(b"truncated\r\n")
    with pytest.raises(SystemExit, match="cl100k_base"):
        _evaluate_spec(monkeypatch, tmp_path, litellm_files=[(str(source), str(TOKENIZERS))])

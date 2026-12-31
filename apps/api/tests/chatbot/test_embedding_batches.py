"""Official embedding request limits apply to durable and query-scoped SDK resources."""

import json

import httpx
import pytest
from aimlab.sag.config import EmbeddingConfig

from sag_api.core.chatbot_config import Environment
from sag_api.core.errors import ConfigurationError
from sag_api.sag.adapters import build_adapters

VL_PATH = "/services/embeddings/multimodal-embedding/multimodal-embedding"


@pytest.fixture
def embedding_http(monkeypatch):
    requests, clients = [], []
    response_options = {"limit": 20, "fail_batch": None, "response": None}

    def respond(request):
        body = json.loads(request.content)
        texts = body["input"]
        vl_api = request.url.path.endswith(VL_PATH)
        if vl_api:
            if not response_options.get("images"):
                assert all(set(item) == {"text"} for item in texts["contents"])
            texts = [item.get("text", "") for item in texts["contents"]]
        requests.append((request, body, texts))
        if response_options["response"] is not None:
            return response_options["response"]
        if len(texts) > response_options["limit"] or len(requests) == response_options["fail_batch"]:
            return httpx.Response(400, json={"error": {"message": "Invalid embedding batch"}})
        rows = [
            {"index": index, "embedding": [float(text) if text.isdecimal() else 0.0, 0.0, 1.0]}
            for index, text in reversed(list(enumerate(texts)))
        ]
        if vl_api:
            return httpx.Response(200, json={"output": {"embeddings": rows}})
        return httpx.Response(
            200,
            json={
                "object": "list",
                "model": body["model"],
                "data": rows,
                "usage": {"prompt_tokens": len(texts), "total_tokens": len(texts)},
            },
        )

    # Keep each SDK in charge of constructing and closing its own HTTP client.
    init = httpx.AsyncClient.__init__

    def init_mock_transport(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(respond)
        init(self, *args, **kwargs)
        clients.append(self)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", init_mock_transport)
    return requests, clients, response_options


def create_adapter(isolate, model, endpoint, *, query=False, keyless=False):
    isolate.stock.embedding_model = model
    if query:
        isolate.environment = Environment(
            {
                "SAG_CHATBOT_EMBEDDING_ENABLED": "true",
                "SAG_CHATBOT_EMBEDDING_API_KEY": "" if keyless else "query-key",
                "SAG_CHATBOT_EMBEDDING_BASE_URL": endpoint,
            }
        )
    return build_adapters().create_embedding(
        config=EmbeddingConfig(
            model=model,
            api_key="durable-key",
            base_url="https://stock.invalid/v1" if query else endpoint,
            schema_dimensions=3,
            request_dimensions=3,
            max_retries=0,
        )
    )


@pytest.mark.parametrize("query", [False, True])
@pytest.mark.parametrize(
    "model,endpoint,count,limit,sizes,path",
    [
        ("embedding-3", "https://open.bigmodel.cn/api/paas/v4", 65, 64, [64, 1], "/embeddings"),
        (
            "qwen3.7-text-embedding",
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            50,
            20,
            [20, 20, 10],
            "/embeddings",
        ),
        (
            "qwen3.7-text-embedding",
            "https://workspace-123.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
            21,
            20,
            [20, 1],
            "/embeddings",
        ),
        ("qwen3-vl-embedding", "https://proxy.invalid/api/v1", 21, 20, [20, 1], VL_PATH),
        ("text-embedding-v4", "https://dashscope.aliyuncs.com/compatible-mode/v1", 23, 10, [10, 10, 3], "/embeddings"),
    ],
)
async def test_official_batches_preserve_vector_order(
    isolate, embedding_http, model, endpoint, count, limit, sizes, path, query
):
    requests, clients, options = embedding_http
    options["limit"] = limit
    adapter = create_adapter(isolate, model, endpoint, query=query)
    texts = [str(index) for index in range(count)]
    try:
        async with isolate.scope(query=query):
            vectors = await adapter.batch_generate(texts)
        assert vectors == [[float(index), 0.0, 1.0] for index in range(count)]
        assert [len(batch) for _, _, batch in requests] == sizes
        assert [text for _, _, batch in requests for text in batch] == texts
        native = path != "/embeddings"
        expected_url = (endpoint.replace("/compatible-mode/v1", "/api/v1") if native else endpoint) + path
        for request, body, _ in requests:
            assert str(request.url) == expected_url
            assert request.headers["user-agent"].startswith("dashscope-sdk-python/") == native
            assert body["model"] == model
            if native:
                assert body["parameters"]["dimension"] == 3
            else:
                assert body["dimensions"] == 3
        assert all(
            request.headers["authorization"] == ("Bearer query-key" if query else "Bearer durable-key")
            for request, _, _ in requests
        )
    finally:
        await adapter.close()
    assert clients and all(client.is_closed for client in clients)


@pytest.mark.parametrize("query", [False, True])
@pytest.mark.parametrize(
    "model,endpoint,path",
    [
        ("qwen3.7-text-embedding", "https://api.302ai.cn/v1", "/embeddings"),
        ("team/Qwen3-Embedding-4B", "https://proxy.invalid/relay/v1", "/embeddings"),
        ("embedding-3", "https://api.302ai.cn/v1", "/embeddings"),
        ("custom-embedding", "https://dashscope.aliyuncs.com/compatible-mode/v1", "/embeddings"),
    ],
)
async def test_other_embedding_services_keep_their_batch_behavior(
    isolate, embedding_http, model, endpoint, path, query
):
    requests, _, options = embedding_http
    options["limit"] = 100
    adapter = create_adapter(isolate, model, endpoint, query=query)
    try:
        async with isolate.scope(query=query):
            vectors = await adapter.batch_generate([str(index) for index in range(65)])
        assert len(vectors) == 65
        assert [len(batch) for _, _, batch in requests] == [65]
        assert str(requests[0][0].url) == endpoint + path
        assert requests[0][0].headers["user-agent"].startswith("dashscope-sdk-python/") == (path == VL_PATH)
    finally:
        await adapter.close()


async def test_keyless_query_batches_keep_authorization_absent(isolate, embedding_http):
    requests, clients, _ = embedding_http
    adapter = create_adapter(
        isolate, "qwen3.7-text-embedding", "https://dashscope.aliyuncs.com/compatible-mode/v1", query=True, keyless=True
    )
    try:
        async with isolate.scope(query=True):
            vectors = await adapter.batch_generate(texts=[str(index) for index in range(21)])
        assert vectors == [[float(index), 0.0, 1.0] for index in range(21)]
        assert [len(batch) for _, _, batch in requests] == [20, 1]
        assert all("authorization" not in request.headers for request, _, _ in requests)
        assert clients and all(client.is_closed for client in clients)
    finally:
        await adapter.close()


@pytest.mark.parametrize("vector", [[0, 0, 0], [1, 2]])
async def test_query_batches_refuse_unusable_vectors(isolate, embedding_http, vector):
    _, _, options = embedding_http
    options["response"] = httpx.Response(200, json={"data": [{"index": 0, "embedding": vector}]})
    adapter = create_adapter(isolate, "example", "https://query.invalid/v1", query=True, keyless=True)
    try:
        async with isolate.scope(query=True):
            with pytest.raises(ConfigurationError, match="malformed vectors"):
                await adapter.batch_generate(["example"])
    finally:
        await adapter.close()


@pytest.mark.parametrize("query_key", ["query-key", ""])
async def test_image_queries_use_the_operation_embedding_connection(
    isolate, embedding_http, monkeypatch, tmp_path, query_key,
):
    from sag_api.core import chatbot_runtime as rt
    from sag_api.sag.image_vectors import build_multimodal_embedding_adapter, embed_query_vector

    requests, clients, options = embedding_http
    options["images"] = True
    monkeypatch.setenv("DASHSCOPE_API_KEY", "unrelated-sdk-key")
    stock = isolate.stock
    stock.embedding_model = "qwen3-vl-embedding"
    isolate.environment = Environment({
        "SAG_CHATBOT_EMBEDDING_ENABLED": "true",
        "SAG_CHATBOT_EMBEDDING_BASE_URL": "https://query.invalid/api/v1",
        "SAG_CHATBOT_EMBEDDING_API_KEY": query_key,
    })
    image = tmp_path / "upload.png"
    image.write_bytes(b"fixture")
    async with isolate.scope():
        # A settings save affects the next operation, including standalone searches.
        isolate.environment = Environment({})
        for text, path in (("text", None), ("", str(image)), ("joint", str(image))):
            assert await embed_query_vector(stock, text=text, image_path=path) == [0.0, 0.0, 1.0]
        assert len(clients) == 1 and not clients[0].is_closed
        assert not rt.query_scope.get()
        assert [set(body["input"]["contents"][0]) for _, body, _ in requests] == [
            {"text"}, {"image"}, {"text", "image"},
        ]
        for request, body, _ in requests:
            assert request.url.host == "query.invalid"
            assert request.headers.get("authorization") == ("Bearer query-key" if query_key else None)
            assert body["model"] == stock.embedding_model and body["parameters"]["dimension"] == 3
        async with isolate.scope(query=True):
            indexing = build_multimodal_embedding_adapter(stock)
            try:
                await indexing.generate_multimodal(requests[1][1]["input"]["contents"][0])
            finally:
                await indexing.close()
        # After an index switch the old query adapter no longer matches the vector space.
        stock.active_vector_generation = "a" * 32
        await embed_query_vector(stock, text="new generation")
    await embed_query_vector(stock, text="disabled")
    assert len(requests) == 6 and all(client.is_closed for client in clients)
    for request, _, _ in requests[3:]:
        assert request.url.host == "stock-embedding.invalid"
        assert request.headers["authorization"] == "Bearer stock-embedding-key"


@pytest.mark.parametrize("query", [False, True])
async def test_failed_sub_batch_does_not_return_partial_vectors_or_request_later_batches(
    isolate, embedding_http, query
):
    from aimlab.sag.exceptions import AIError

    from sag_api.core.errors import UpstreamError

    requests, clients, options = embedding_http
    options["fail_batch"] = 2
    adapter = create_adapter(
        isolate, "qwen3.7-text-embedding", "https://dashscope.aliyuncs.com/compatible-mode/v1", query=query
    )
    try:
        with pytest.raises(UpstreamError if query else AIError):
            async with isolate.scope(query=query):
                await adapter.batch_generate([str(index) for index in range(50)])
        assert [len(batch) for _, _, batch in requests] == [20, 20]
    finally:
        await adapter.close()
    assert clients and all(client.is_closed for client in clients)


@pytest.mark.parametrize(
    "response,expected_code",
    [
        (None, None),
        ({"code": "InvalidApiKey", "message": "provider-secret"}, "EMBEDDING_AUTH_FAILED"),
        ({"code": "Throttling", "message": "provider-secret"}, "EMBEDDING_UNAVAILABLE"),
        (
            {"output": {"embeddings": [{"index": 0, "embedding": [1.0, 2.0]}]}},
            "EMBEDDING_INVALID_RESPONSE",
        ),
    ],
)
async def test_qwen_vl_connection_probe_handles_native_responses(
    isolate, embedding_http, response, expected_code
):
    from sag_api.sag.embedding_probe import probe_embedding_connection

    requests, clients, options = embedding_http
    options["response"] = None if response is None else httpx.Response(200, json=response)
    configuration = isolate.stock.model_copy(
        update={
            "embedding_model": "qwen3-vl-embedding",
            "embedding_api_key": "test-key",
            "embedding_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "embedding_schema_dimensions": 3,
            "embedding_request_dimensions": 3,
        }
    )

    result = await probe_embedding_connection(configuration)

    assert result["ok"] is (expected_code is None)
    assert result.get("code") == expected_code
    assert "provider-secret" not in str(result)
    assert requests[0][0].url.path.endswith(VL_PATH)
    assert clients and all(client.is_closed for client in clients)


async def test_query_embedding_uses_configured_input_token_limit(isolate):
    isolate.stock = isolate.stock.model_copy(update={"embedding_max_tokens": 4096})
    snapshot = isolate.snapshot()
    try:
        assert snapshot.adapter("embedding").config.max_tokens == 4096
    finally:
        await snapshot.close()


async def test_connection_probe_uses_configured_input_token_limit(isolate, monkeypatch):
    from sag_api.sag import embedding_probe

    captured = []

    class ProbeAdapter:
        async def generate(self, _text):
            return [0.0, 0.0, 1.0]

        async def close(self):
            return None

    def capture_config(_adapter, config):
        captured.append(config)
        return ProbeAdapter()

    monkeypatch.setattr(embedding_probe, "apply_embedding_policy", capture_config)
    configuration = isolate.stock.model_copy(
        update={"embedding_api_key": "test-key", "embedding_max_tokens": 4096}
    )

    result = await embedding_probe.probe_embedding_connection(configuration)

    assert result["ok"] is True
    assert captured[0].max_tokens == 4096

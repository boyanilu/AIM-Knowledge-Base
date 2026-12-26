from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aimlab.sag.db import SourceEvent
from aimlab.sag.exceptions import AIAuthError, AIError, AIInvalidRequestError, AITransientError, VectorSyncError
from aimlab.sag.modules.extract.saver import EventSaver

from sag_api.sag.event_embeddings import install_event_embedding_recovery


@pytest.fixture
def event_batch():
    repo = SimpleNamespace(
        INDEX_NAME="events", vector_store=SimpleNamespace(provider="local"),
        upsert_documents=AsyncMock(return_value=SimpleNamespace(success_count=2, failed_items=[])),
    )
    embedding = SimpleNamespace(batch_generate=AsyncMock(side_effect=AITransientError("limit")), generate=AsyncMock())
    extractor = SimpleNamespace(
        _saver=None, session_factory=object(), repositories=SimpleNamespace(events=repo), embedding=embedding,
    )
    install_event_embedding_recovery(SimpleNamespace(_extractor=extractor))
    saver = extractor._saver
    saver._event_repo_or_none = repo
    config = SimpleNamespace(
        write_plan=SimpleNamespace(write_event_title_vectors=False),
        embedding_max_length=4, embedding_batch_size=1, embedding_concurrency=2,
        vector_batch_size=50, vector_write_concurrency=1,
    )
    events = [SourceEvent(id=name, title=name, content="content") for name in ("a", "b")]
    return saver, events, config, repo


@pytest.mark.parametrize(
    ("other_error", "retryable"),
    [
        (AITransientError("unavailable"), True),
        (AIAuthError("unauthorized"), False),
        (AIInvalidRequestError("invalid request"), False),
        (AIError("invalid vector dimension"), False),
        (RuntimeError("unknown"), False),
    ],
)
async def test_all_final_event_errors_must_be_retryable_across_batches(event_batch, other_error, retryable):
    saver, events, config, repo = event_batch

    async def fail(text):
        if text.startswith("a"):
            raise AITransientError("rate limit")
        raise other_error

    saver.embedding.generate.side_effect = fail
    with pytest.raises(VectorSyncError) as caught:
        await saver._sync_events(events, config, preserve_retryability=True)
    assert caught.value.failed_ids == ("a", "b")
    assert caught.value.retryable is retryable
    repo.upsert_documents.assert_not_awaited()


async def test_partial_event_failure_does_not_write_incomplete_batch(event_batch):
    saver, events, config, repo = event_batch
    config.embedding_batch_size = 2
    saver.embedding.generate.side_effect = [[1.0], AITransientError("rate limited")]
    with pytest.raises(VectorSyncError) as caught:
        await saver._sync_events(events, config, preserve_retryability=True)
    assert caught.value.failed_ids == ("b",)
    assert caught.value.retryable is True
    repo.upsert_documents.assert_not_awaited()


async def test_event_fallback_preserves_title_content_order_and_truncation(event_batch):
    saver, events, config, repo = event_batch
    config.write_plan.write_event_title_vectors = True
    config.embedding_batch_size = 2
    saver.embedding.generate.side_effect = [[1.0], [2.0], [3.0], [4.0]]
    result = await saver._sync_events(events, config, preserve_retryability=True)
    assert result["indexed"] == 2
    assert [call.args[0] for call in saver.embedding.generate.await_args_list] == ["a", "a\n\ncont", "b", "b\n\ncont"]
    _, documents = repo.upsert_documents.await_args.args
    assert [(doc["id"], doc["title_vector"], doc["content_vector"]) for doc in documents] == [
        ("a", [1.0], [2.0]), ("b", [3.0], [4.0]),
    ]


@pytest.mark.parametrize("reuse", [False, True])
async def test_unguarded_and_reuse_calls_keep_the_sdk_path(event_batch, monkeypatch, reuse):
    saver, events, config, _ = event_batch
    original = AsyncMock()
    monkeypatch.setattr(EventSaver, "_batch_sync_events", original)
    vectors = object() if reuse else None
    await saver._sync_events(events, config, preserve_retryability=reuse, reuse_vectors=vectors)
    original.assert_awaited_once_with(events, config, preserve_retryability=reuse, reuse_vectors=vectors)
